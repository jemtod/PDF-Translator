"""PDF extraction, translation, and document export helpers.

The functions in this module keep the output format small and plain so they
can be used from Streamlit as well as from tests and scripts. Extraction
metadata is retained on every block; callers that only need the original API
can continue to read ``block["text"]`` and ``block["size"]``.
"""

from __future__ import annotations

import io
import json
import logging
import random
import re
import time
import uuid
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from typing import Any, Callable, Mapping, Sequence

import pdfplumber
from deep_translator import GoogleTranslator
from docx import Document
from docx.shared import Inches, Pt

logger = logging.getLogger(__name__)

DEFAULT_MAX_CHARS = 3500
DEFAULT_LINE_TOLERANCE = 4.0


class LibreTranslateClient:
    """Small standard-library client for a LibreTranslate-compatible server."""

    def __init__(
        self,
        url: str,
        *,
        source: str = "auto",
        target: str = "id",
        api_key: str | None = None,
        timeout: float = 60,
    ) -> None:
        if not url.strip():
            raise ValueError("libretranslate_url cannot be empty")
        self.url = url.rstrip("/") + "/translate"
        self.source = source
        self.target = target
        self.api_key = api_key
        self.timeout = timeout

    def translate(self, text: str) -> str:
        payload: dict[str, str] = {
            "q": text,
            "source": self.source,
            "target": self.target,
            "format": "text",
        }
        if self.api_key:
            payload["api_key"] = self.api_key
        request = urllib.request.Request(
            self.url,
            data=urllib.parse.urlencode(payload).encode("utf-8"),
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                data = json.loads(response.read().decode("utf-8"))
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
            raise RuntimeError(f"LibreTranslate request failed: {exc}") from exc
        translated = data.get("translatedText")
        if not translated:
            raise RuntimeError("LibreTranslate returned no translatedText")
        return str(translated)


def _rewind(file: Any) -> None:
    seek = getattr(file, "seek", None)
    if callable(seek):
        seek(0)


def _word_size(word: Mapping[str, Any]) -> float:
    try:
        size = float(word.get("size", 12) or 12)
        return size if size > 0 else 12.0
    except (TypeError, ValueError):
        return 12.0


def _group_words_into_lines(
    words: Sequence[Mapping[str, Any]],
    tolerance: float = DEFAULT_LINE_TOLERANCE,
    page_width: float = 0,
) -> list[dict[str, Any]]:
    """Group words with similar vertical positions into lines."""
    if not words:
        return []
    ordered = sorted(
        words,
        key=lambda word: (
            float(word.get("top", 0) or 0),
            float(word.get("x0", 0) or 0),
        ),
    )
    lines: list[list[Mapping[str, Any]]] = []
    line_tops: list[float] = []
    for word in ordered:
        top = float(word.get("top", 0) or 0)
        best_index: int | None = None
        best_distance = tolerance
        for index, line_top in enumerate(line_tops):
            distance = abs(top - line_top)
            if distance <= best_distance:
                best_index = index
                best_distance = distance
        if best_index is None:
            lines.append([word])
            line_tops.append(top)
        else:
            lines[best_index].append(word)
            line_tops[best_index] = sum(
                float(item.get("top", 0) or 0) for item in lines[best_index]
            ) / len(lines[best_index])

    output: list[dict[str, Any]] = []
    horizontal_gap_limit = max(28.0, page_width * 0.05)
    for row_words in lines:
        row_words = sorted(row_words, key=lambda word: float(word.get("x0", 0) or 0))
        # Words from opposite columns often share a baseline. Split the row at
        # a wide horizontal gutter before formatting the individual lines.
        segments: list[list[Mapping[str, Any]]] = []
        for word in row_words:
            if not segments:
                segments.append([word])
                continue
            previous = segments[-1][-1]
            gap = float(word.get("x0", 0) or 0) - float(previous.get("x1", 0) or 0)
            if gap > horizontal_gap_limit:
                segments.append([word])
            else:
                segments[-1].append(word)
        for line_words in segments:
            output.extend(_format_word_line(line_words))
    return output


def _format_word_line(line_words: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    line_words = sorted(line_words, key=lambda word: float(word.get("x0", 0) or 0))
    text = " ".join(str(word.get("text", "")) for word in line_words).strip()
    if not text:
        return []
    x0 = min(float(word.get("x0", 0) or 0) for word in line_words)
    x1 = max(float(word.get("x1", 0) or 0) for word in line_words)
    top = min(float(word.get("top", 0) or 0) for word in line_words)
    bottom = max(float(word.get("bottom", top) or top) for word in line_words)
    return [
        {
            "text": text,
            "size": max(_word_size(word) for word in line_words),
            "x0": x0,
            "x1": x1,
            "top": top,
            "bottom": bottom,
        }
    ]


def _order_lines(lines: Sequence[Mapping[str, Any]], page_width: float) -> list[dict[str, Any]]:
    """Return reading order with a conservative two-column heuristic."""
    normal = lambda: [dict(line) for line in sorted(lines, key=lambda item: (item["top"], item["x0"]))]
    if len(lines) < 4 or page_width <= 0:
        return normal()
    starts = sorted(float(line["x0"]) for line in lines)
    gaps = [
        (starts[index + 1] - starts[index], index)
        for index in range(len(starts) - 1)
    ]
    largest_gap, gap_index = max(gaps)
    left_count = gap_index + 1
    right_count = len(starts) - left_count
    if largest_gap < page_width * 0.12 or left_count < 2 or right_count < 2:
        return normal()
    split = (starts[gap_index] + starts[gap_index + 1]) / 2
    full_width = [
        dict(line)
        for line in lines
        if float(line["x1"]) - float(line["x0"]) > page_width * 0.65
    ]
    full_ids = {(line["text"], line["top"], line["x0"]) for line in full_width}
    left = [
        dict(line)
        for line in lines
        if float(line["x0"]) <= split and (line["text"], line["top"], line["x0"]) not in full_ids
    ]
    right = [
        dict(line)
        for line in lines
        if float(line["x0"]) > split and (line["text"], line["top"], line["x0"]) not in full_ids
    ]
    key = lambda item: (item["top"], item["x0"])
    full_width.sort(key=key)
    columns = sorted(left + right, key=key)
    ordered: list[dict[str, Any]] = []
    for full_line in full_width:
        earlier = [line for line in columns if line["top"] < full_line["top"]]
        if earlier:
            ordered.extend(sorted((line for line in earlier if line["x0"] <= split), key=key))
            ordered.extend(sorted((line for line in earlier if line["x0"] > split), key=key))
            earlier_ids = {(line["text"], line["top"], line["x0"]) for line in earlier}
            columns = [
                line for line in columns
                if (line["text"], line["top"], line["x0"]) not in earlier_ids
            ]
        ordered.append(full_line)
    ordered.extend(sorted((line for line in columns if line["x0"] <= split), key=key))
    ordered.extend(sorted((line for line in columns if line["x0"] > split), key=key))
    return ordered


def extract_text_from_pdf(
    file: Any,
    *,
    max_pages: int | None = None,
    line_tolerance: float = DEFAULT_LINE_TOLERANCE,
    use_ocr: bool = False,
    ocr_languages: str = "eng",
) -> list[dict[str, Any]]:
    """Extract text blocks and basic layout metadata from a PDF.

    Every returned dictionary includes ``text``, ``size``, and ``page`` plus
    coordinates where available. When no text layer is present, ``use_ocr``
    enables the optional Tesseract fallback.
    """
    _rewind(file)
    structured_content: list[dict[str, Any]] = []
    with pdfplumber.open(file) as pdf:
        pages = pdf.pages if max_pages is None else pdf.pages[: max(0, max_pages)]
        for page_number, page in enumerate(pages, start=1):
            try:
                words = page.extract_words(
                    keep_blank_chars=False,
                    use_text_flow=False,
                    extra_attrs=["size"],
                )
            except TypeError:
                words = page.extract_words(keep_blank_chars=False, use_text_flow=False)
            page_width = float(getattr(page, "width", 0) or 0)
            page_height = float(getattr(page, "height", 0) or 0)
            lines = _group_words_into_lines(words or [], line_tolerance, page_width)
            for line in _order_lines(lines, page_width):
                block = dict(line)
                block["page"] = page_number
                block["page_width"] = page_width
                block["page_height"] = page_height
                structured_content.append(block)
    if use_ocr:
        extracted_pages = {int(block["page"]) for block in structured_content if block.get("page")}
        scanned_pages = [
            page_number
            for page_number, page in enumerate(pages, start=1)
            if page_number not in extracted_pages
        ]
        if scanned_pages:
            structured_content.extend(
                extract_text_with_ocr(
                    file,
                    languages=ocr_languages,
                    max_pages=max_pages,
                    page_numbers=scanned_pages,
                )
            )
            structured_content.sort(key=lambda block: (int(block.get("page", 0)), block.get("top", 0), block.get("x0", 0)))
    return structured_content


def extract_text_with_ocr(
    file: Any,
    *,
    languages: str = "eng",
    dpi: int = 200,
    max_pages: int | None = None,
    page_numbers: Sequence[int] | None = None,
) -> list[dict[str, Any]]:
    """Extract text from scanned PDFs using optional pdf2image/Tesseract."""
    try:
        import pytesseract
        from pdf2image import convert_from_bytes
    except ImportError as exc:  # pragma: no cover - optional environment
        raise RuntimeError(
            "OCR requires the optional packages pdf2image and pytesseract."
        ) from exc
    _rewind(file)
    if isinstance(file, str):
        with open(file, "rb") as handle:
            pdf_bytes = handle.read()
    elif isinstance(file, (bytes, bytearray)):
        pdf_bytes = bytes(file)
    else:
        pdf_bytes = file.read()
    target_pages = list(page_numbers) if page_numbers is not None else None
    if target_pages is None:
        images = convert_from_bytes(pdf_bytes, dpi=dpi, first_page=1, last_page=max_pages)
        target_pages = list(range(1, len(images) + 1))
    else:
        images = []
        actual_pages = []
        for page_number in target_pages:
            page_images = convert_from_bytes(
                pdf_bytes, dpi=dpi, first_page=page_number, last_page=page_number
            )
            if page_images:
                images.append(page_images[0])
                actual_pages.append(page_number)
        target_pages = actual_pages
    blocks: list[dict[str, Any]] = []
    for page_number, image in zip(target_pages, images):
        data = pytesseract.image_to_data(
            image, lang=languages, output_type=pytesseract.Output.DICT
        )
        lines: dict[tuple[int, int, int], list[tuple[int, str, float]]] = {}
        for index, raw_text in enumerate(data.get("text", [])):
            text = str(raw_text).strip()
            try:
                confidence = float(data.get("conf", [0])[index] or 0)
            except (TypeError, ValueError):
                confidence = 0
            if not text or confidence < 0:
                continue
            key = (
                int(data.get("block_num", [0])[index]),
                int(data.get("par_num", [0])[index]),
                int(data.get("line_num", [0])[index]),
            )
            lines.setdefault(key, []).append(
                (int(data.get("left", [0])[index]), text, confidence)
            )
        for words in lines.values():
            words.sort(key=lambda value: value[0])
            text = " ".join(value[1] for value in words).strip()
            if text:
                blocks.append(
                    {
                        "text": text,
                        "size": 12.0,
                        "page": page_number,
                        "ocr_confidence": sum(value[2] for value in words) / len(words),
                    }
                )
    return blocks


def _split_long_text(text: str, max_chars: int) -> list[str]:
    """Split a long block on paragraph, sentence, or word boundaries."""
    if len(text) <= max_chars:
        return [text]
    chunks: list[str] = []
    remaining = text.strip()
    while len(remaining) > max_chars:
        boundary = remaining.rfind("\n", 0, max_chars + 1)
        extra = 0
        if boundary < max_chars // 2:
            boundary = remaining.rfind(". ", 0, max_chars + 1)
            if boundary >= max_chars // 2:
                extra = 1
        if boundary < max_chars // 2:
            boundary = remaining.rfind(" ", 0, max_chars + 1)
        if boundary <= 0:
            boundary = max_chars
            extra = 0
        chunks.append(remaining[: boundary + extra].strip())
        remaining = remaining[boundary + extra :].strip()
    if remaining:
        chunks.append(remaining)
    return [chunk for chunk in chunks if chunk]


def _translate_once(translator: Any, text: str) -> str:
    result = translator(text) if callable(translator) else translator.translate(text)
    if result is None:
        raise ValueError("Translation provider returned no text")
    return str(result)


def _translate_with_retry(
    translator: Any,
    text: str,
    *,
    max_retries: int,
    retry_delay: float,
) -> str:
    last_error: Exception | None = None
    for attempt in range(max(1, max_retries)):
        try:
            return _translate_once(translator, text)
        except Exception as exc:
            last_error = exc
            if attempt + 1 < max(1, max_retries) and retry_delay > 0:
                time.sleep(retry_delay * (2**attempt) + random.uniform(0, retry_delay / 4))
    assert last_error is not None
    raise last_error


def translate_content(
    content_blocks: Sequence[Mapping[str, Any]],
    source_lang: str = "auto",
    target_lang: str = "id",
    *,
    translator: Any | None = None,
    provider: str = "google",
    libretranslate_url: str | None = None,
    api_key: str | None = None,
    max_chars: int = DEFAULT_MAX_CHARS,
    max_retries: int = 3,
    retry_delay: float = 0.5,
    glossary: Mapping[str, str] | None = None,
    on_progress: Callable[[int, int], None] | None = None,
    progress_callback: Callable[[int, int], None] | None = None,
) -> list[dict[str, Any]]:
    """Translate blocks safely while preserving block boundaries.

    ``translator`` can be a deep-translator instance or callable. A failed
    block remains unchanged and receives ``translation_error`` metadata.
    ``progress_callback`` is an alias kept for integration compatibility.
    """
    if progress_callback is not None:
        on_progress = progress_callback
    if max_chars < 100:
        raise ValueError("max_chars must be at least 100")
    if translator is None:
        if provider == "google":
            translator = GoogleTranslator(source=source_lang, target=target_lang)
        elif provider == "libretranslate":
            if not libretranslate_url:
                raise ValueError(
                    "libretranslate_url is required when provider='libretranslate'"
                )
            translator = LibreTranslateClient(
                libretranslate_url,
                source=source_lang,
                target=target_lang,
                api_key=api_key,
            )
        else:
            raise ValueError(f"Unsupported translation provider: {provider}")
    results: list[dict[str, Any]] = [dict(block) for block in content_blocks]
    units: list[tuple[int, str]] = []
    for index, block in enumerate(content_blocks):
        text = str(block.get("text", "")).strip()
        if text:
            units.extend((index, part) for part in _split_long_text(text, max_chars))
    total = len(units)
    completed = 0
    if on_progress:
        on_progress(0, total)
    if not units:
        return results

    separator = f"\n\nPDFTRANSLATOR_{uuid.uuid4().hex.upper()}\n\n"
    glossary = glossary or {}
    ordered_terms = sorted(
        ((str(source), str(target)) for source, target in glossary.items() if str(source)),
        key=lambda pair: len(pair[0]),
        reverse=True,
    )
    protected_terms: dict[str, tuple[str, str]] = {}

    def protect_terms(text: str) -> str:
        for term_index, (source_term, target_term) in enumerate(ordered_terms):
            marker = f"QXZTERM{term_index}ZXQ"
            updated, count = re.subn(re.escape(source_term), marker, text, flags=re.IGNORECASE)
            if count:
                protected_terms[marker] = (source_term, target_term)
                text = updated
        return text

    def restore_terms(text: str) -> str:
        for marker, (_, target_term) in protected_terms.items():
            text = re.sub(re.escape(marker), lambda _: target_term, text, flags=re.IGNORECASE)
        return text

    units = [(index, protect_terms(text)) for index, text in units]
    batches: list[list[tuple[int, str]]] = []
    current: list[tuple[int, str]] = []
    current_size = 0
    for unit in units:
        unit_size = len(unit[1])
        additional = unit_size + (len(separator) if current else 0)
        if current and current_size + additional > max_chars:
            batches.append(current)
            current = []
            current_size = 0
        current.append(unit)
        current_size += unit_size + (len(separator) if len(current) > 1 else 0)
    if current:
        batches.append(current)

    assembled: dict[int, list[str]] = {index: [] for index, _ in units}
    unit_counts = Counter(index for index, _ in units)
    failed_units: set[int] = set()
    for batch in batches:
        source = separator.join(text for _, text in batch)
        translated_parts: list[str] | None = None
        try:
            translated = _translate_with_retry(
                translator, source, max_retries=max_retries, retry_delay=retry_delay
            )
            candidate = [part.strip() for part in translated.split(separator)]
            if len(candidate) != len(batch):
                candidate = [part.strip() for part in re.split(re.escape(separator.strip()), translated)]
            if len(candidate) == len(batch):
                translated_parts = candidate
        except Exception as exc:
            logger.warning("Batch translation failed: %s", exc)

        for position, (index, text) in enumerate(batch):
            translated_text: str | None = None
            error: str | None = None
            if translated_parts is not None:
                translated_text = translated_parts[position]
            else:
                try:
                    translated_text = _translate_with_retry(
                        translator, text, max_retries=max_retries, retry_delay=retry_delay
                    )
                except Exception as exc:
                    error = str(exc)
                    logger.warning("Block translation failed: %s", exc)
            if translated_text is not None and translated_text.strip():
                restored = restore_terms(translated_text.strip())
                missing = [marker for marker in protected_terms if marker in text and marker not in translated_text]
                if missing:
                    # Retry this fragment without batching when the provider altered a token.
                    try:
                        source_text = re.sub(
                            r"QXZTERM\d+ZXQ",
                            lambda match: protected_terms.get(match.group(0), (match.group(0), ""))[0],
                            text,
                        )
                        restored = _translate_with_retry(
                            translator, source_text, max_retries=max_retries, retry_delay=retry_delay
                        )
                        for source_term, target_term in ordered_terms:
                            restored = re.sub(re.escape(source_term), lambda _: target_term, restored, flags=re.IGNORECASE)
                    except Exception as exc:
                        results[index]["translation_error"] = f"Glossary token restore failed: {exc}"
                assembled[index].append(restored)
            elif error:
                failed_units.add(index)
                results[index]["translation_error"] = error
            completed += 1
            if on_progress:
                on_progress(completed, total)

    for index, parts in assembled.items():
        if parts and index not in failed_units and len(parts) == unit_counts[index]:
            results[index]["text"] = " ".join(parts)
    return results


def _heading_level(block: Mapping[str, Any], body_size: float) -> int | None:
    explicit = block.get("heading_level")
    if explicit in (1, 2, 3):
        return int(explicit)
    size = float(block.get("size", body_size) or body_size)
    if size < body_size + 2:
        return None
    difference = size - body_size
    return 1 if difference >= 10 else 2 if difference >= 5 else 3


def create_docx(translated_blocks: Sequence[Mapping[str, Any]]) -> io.BytesIO:
    """Create a DOCX while retaining page breaks and font hierarchy."""
    doc = Document()
    sizes = [
        float(block.get("size", 12) or 12)
        for block in translated_blocks
        if float(block.get("size", 12) or 12) > 0
    ]
    if sizes:
        frequencies = Counter(round(size, 1) for size in sizes)
        most_common_count = max(frequencies.values())
        body_size = min(size for size, count in frequencies.items() if count == most_common_count)
    else:
        body_size = 12.0
    previous_page: int | None = None
    for block in translated_blocks:
        text = str(block.get("text", ""))
        if not text:
            continue
        page = block.get("page")
        if previous_page is not None and page is not None and page != previous_page:
            doc.add_page_break()
        previous_page = int(page) if page is not None else previous_page
        level = _heading_level(block, body_size)
        if level is not None:
            doc.add_heading(text, level=level)
        else:
            paragraph = doc.add_paragraph()
            run = paragraph.add_run(text)
            run.font.size = Pt(float(block.get("size", body_size) or body_size))
            x0 = float(block.get("x0", 0) or 0)
            if x0 > 0:
                paragraph.paragraph_format.left_indent = Inches(min(x0 / 72, 6))
    buffer = io.BytesIO()
    doc.save(buffer)
    buffer.seek(0)
    return buffer


def content_to_json(content_blocks: Sequence[Mapping[str, Any]]) -> str:
    """Serialize extracted or translated blocks for downstream processing."""
    return json.dumps(list(content_blocks), ensure_ascii=False, indent=2)


def create_pdf(translated_blocks: Sequence[Mapping[str, Any]]) -> io.BytesIO:
    """Create a readable, reflowed PDF (not a visual overlay of the source)."""
    try:
        from reportlab.lib import colors
        from reportlab.lib.enums import TA_LEFT
        from reportlab.lib.pagesizes import A4
        from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
        from reportlab.pdfbase import pdfmetrics
        from reportlab.pdfbase.cidfonts import UnicodeCIDFont
        from reportlab.pdfbase.ttfonts import TTFont
        from reportlab.platypus import PageBreak, Paragraph, SimpleDocTemplate, Spacer
        from xml.sax.saxutils import escape
    except ImportError as exc:  # pragma: no cover - optional installation
        raise RuntimeError("PDF export requires reportlab. Install requirements.txt.") from exc

    all_text = "".join(str(block.get("text", "")) for block in translated_blocks)
    has_hangul = any("\uac00" <= char <= "\ud7af" for char in all_text)
    has_kana = any("\u3040" <= char <= "\u30ff" for char in all_text)
    has_han = any("\u3400" <= char <= "\u9fff" for char in all_text)
    font_name = "Helvetica"
    cid_font = (
        "HYSMyeongJo-Medium" if has_hangul
        else "HeiseiMin-W3" if has_kana
        else "STSong-Light" if has_han
        else None
    )
    if cid_font:
        pdfmetrics.registerFont(UnicodeCIDFont(cid_font))
        font_name = cid_font
    font_candidates = (
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/truetype/liberation2/LiberationSans-Regular.ttf",
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
        "/usr/share/fonts/truetype/noto/NotoSans-Regular.ttf",
        "/Library/Fonts/Arial Unicode.ttf",
        "C:/Windows/Fonts/arial.ttf",
    )
    if cid_font is None:
        for font_path in font_candidates:
            try:
                candidate = TTFont("TranslatorUnicode", font_path)
                unsupported = [
                    char for char in all_text
                    if ord(char) > 255 and ord(char) not in candidate.face.charToGlyph
                ]
                if unsupported:
                    continue
                pdfmetrics.registerFont(candidate)
                font_name = "TranslatorUnicode"
                break
            except Exception:
                continue

    buffer = io.BytesIO()
    doc = SimpleDocTemplate(
        buffer,
        pagesize=A4,
        rightMargin=52,
        leftMargin=52,
        topMargin=52,
        bottomMargin=52,
        title="Translated document",
    )
    styles = getSampleStyleSheet()
    body = ParagraphStyle(
        "TranslatedBody",
        parent=styles["BodyText"],
        fontName=font_name,
        fontSize=10,
        leading=14,
        textColor=colors.HexColor("#202124"),
        alignment=TA_LEFT,
        spaceAfter=7,
    )
    title_style = ParagraphStyle(
        "TranslatedHeading",
        parent=styles["Heading2"],
        fontName=font_name,
        fontSize=14,
        leading=18,
        textColor=colors.HexColor("#17253d"),
        spaceBefore=8,
        spaceAfter=8,
    )
    story = []
    previous_page = None
    sizes = [float(block.get("size", 12) or 12) for block in translated_blocks]
    if sizes:
        frequencies = Counter(round(size, 1) for size in sizes)
        most_common_count = max(frequencies.values())
        body_size = min(size for size, count in frequencies.items() if count == most_common_count)
    else:
        body_size = 12
    for block in translated_blocks:
        text = str(block.get("text", ""))
        if not text.strip():
            continue
        page = block.get("page")
        if previous_page is not None and page is not None and page != previous_page:
            story.append(PageBreak())
        previous_page = page if page is not None else previous_page
        level = _heading_level(block, body_size)
        style = title_style if level is not None else body
        safe_text = escape(text).replace("\n", "<br/>")
        story.append(Paragraph(safe_text, style))
        if level is None:
            story.append(Spacer(1, 2))
    if not story:
        story.append(Paragraph("No translatable text was found.", body))
    doc.build(story)
    buffer.seek(0)
    return buffer
