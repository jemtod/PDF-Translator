"""Streamlit UI for reviewing and translating PDF documents."""

from __future__ import annotations

import hashlib
import io
import json
import re
import zipfile
from pathlib import Path
from typing import Any

import streamlit as st
from pypdf import PdfReader

from translator_utils import content_to_json, create_docx, create_pdf, extract_text_from_pdf, translate_content

APP_TITLE = "PDF Translator"
MAX_UPLOAD_BYTES = 25 * 1024 * 1024
MAX_TOTAL_UPLOAD_BYTES = 100 * 1024 * 1024
MAX_PAGES = 100
MAX_FILES = 20
MAX_TEXT_CHARS = 750_000
LANGUAGES = {
    "English": "en",
    "Indonesian": "id",
    "Vietnamese": "vi",
    "French": "fr",
    "Spanish": "es",
    "German": "de",
    "Japanese": "ja",
    "Korean": "ko",
    "Chinese (simplified)": "zh-CN",
    "Auto-detect source": "auto",
}


def _safe_name(name: str) -> str:
    stem = Path(name).stem or "translated"
    stem = re.sub(r"[^A-Za-z0-9._-]+", "_", stem).strip("._")
    return stem[:80] or "translated"


def _file_key(data: bytes, use_ocr: bool, ocr_languages: str) -> str:
    settings = f"\x00ocr={int(use_ocr)};languages={ocr_languages}".encode("utf-8")
    return hashlib.sha256(data + settings).hexdigest()


def _preview(blocks: list[dict[str, Any]]) -> str:
    return "\n".join(str(block.get("text", "")) for block in blocks)


def _blocks_from_edited_text(text: str, template: list[dict[str, Any]]) -> list[dict[str, Any]]:
    lines = text.splitlines()
    result = []
    for index, line in enumerate(lines):
        source = template[min(index, len(template) - 1)] if template else {}
        block = dict(source)
        block["text"] = line
        result.append(block)
    return result


@st.cache_data(show_spinner=False, max_entries=32)
def _extract_cached(file_bytes: bytes, use_ocr: bool, ocr_languages: str) -> list[dict[str, Any]]:
    return extract_text_from_pdf(
        io.BytesIO(file_bytes), max_pages=MAX_PAGES, use_ocr=use_ocr,
        ocr_languages=ocr_languages,
    )


def _read_pdf_info(data: bytes) -> tuple[int | None, str | None]:
    try:
        reader = PdfReader(io.BytesIO(data), strict=False)
        if reader.is_encrypted:
            return None, "PDF berpassword atau terenkripsi. Buka proteksi file sebelum mengunggah."
        pages = len(reader.pages)
        if pages > MAX_PAGES:
            return pages, f"Jumlah halaman ({pages}) melebihi batas {MAX_PAGES}."
        return pages, None
    except Exception as exc:
        return None, f"PDF rusak atau tidak dapat dibaca: {type(exc).__name__}: {exc}"


def _normalise_blocks(blocks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    result = []
    for block in blocks:
        item = dict(block)
        item["text"] = str(item.get("text", ""))
        item["size"] = float(item.get("size", 12) or 12)
        result.append(item)
    return result


def _parse_glossary(raw: str) -> dict[str, str]:
    glossary: dict[str, str] = {}
    for line_number, line in enumerate(raw.splitlines(), start=1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            raise ValueError(f"Baris glossary {line_number} harus memakai format: sumber = terjemahan")
        source, target = (part.strip() for part in line.split("=", 1))
        if not source or not target:
            raise ValueError(f"Baris glossary {line_number} harus berisi istilah dan terjemahan")
        glossary[source] = target
    return glossary


def _translation_signature() -> str:
    payload = json.dumps(
        {
            "source": source_lang,
            "target": target_lang,
            "provider": provider,
            "url": libretranslate_url.rstrip("/"),
            "glossary": glossary,
        },
        sort_keys=True,
        ensure_ascii=False,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _make_zip(items: list[tuple[str, list[dict[str, Any]]]]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for filename, blocks in items:
            base = _safe_name(filename)
            archive.writestr(f"{base}_translated.txt", _preview(blocks))
            archive.writestr(f"{base}_translated.json", content_to_json(blocks))
            archive.writestr(f"{base}_translated.docx", create_docx(blocks).getvalue())
            try:
                archive.writestr(f"{base}_translated.pdf", create_pdf(blocks).getvalue())
            except Exception:
                pass
    buffer.seek(0)
    return buffer.getvalue()


st.set_page_config(page_title=APP_TITLE, page_icon="📄", layout="wide")
st.title("PDF Translator")
st.caption("Terjemahkan PDF, tinjau dan koreksi hasil, lalu ekspor dokumen hasil rekonstruksi.")

with st.sidebar:
    st.header("Pengaturan")
    source_name = st.selectbox("Bahasa sumber", list(LANGUAGES), index=len(LANGUAGES) - 1)
    target_names = [name for name in LANGUAGES if name != "Auto-detect source"]
    target_name = st.selectbox("Bahasa tujuan", target_names, index=1)
    source_lang, target_lang = LANGUAGES[source_name], LANGUAGES[target_name]
    provider_name = st.selectbox("Provider terjemahan", ["Google Translate", "LibreTranslate"])
    provider = "google" if provider_name == "Google Translate" else "libretranslate"
    libretranslate_url = ""
    api_key = ""
    if provider == "libretranslate":
        libretranslate_url = st.text_input("URL server LibreTranslate", placeholder="http://localhost:5000")
        api_key = st.text_input("API key (opsional)", type="password")
        st.caption("Data dikirim ke server pada URL yang dipilih. Gunakan server lokal untuk pemrosesan lokal.")
    else:
        st.caption("Google Translate memproses teks melalui layanan eksternal.")
    use_ocr = st.checkbox("Jalankan OCR pada halaman tanpa teks", value=False)
    ocr_language_options = {
        "English": "eng", "Indonesian": "ind", "Vietnamese": "vie",
        "French": "fra", "Spanish": "spa", "German": "deu",
        "Japanese": "jpn", "Korean": "kor", "Chinese (simplified)": "chi_sim",
    }
    if use_ocr:
        ocr_language_names = st.multiselect(
            "Bahasa OCR", list(ocr_language_options), default=["English", "Indonesian"]
        )
        ocr_languages = "+".join(ocr_language_options[name] for name in ocr_language_names) or "eng"
    else:
        ocr_languages = "eng"
    st.caption(
        f"Batas per PDF: {MAX_UPLOAD_BYTES // (1024 * 1024)} MB dan {MAX_PAGES} halaman; "
        f"maksimal {MAX_FILES} file / {MAX_TOTAL_UPLOAD_BYTES // (1024 * 1024)} MB per proses."
    )

uploaded_files = st.file_uploader(
    "Pilih PDF (dapat memilih beberapa file)",
    type=["pdf"],
    accept_multiple_files=True,
    help="Setiap file dibatasi 25 MB dan 100 halaman.",
)
if not uploaded_files:
    st.info("Upload PDF untuk memulai.")
    st.stop()

if len(uploaded_files) > MAX_FILES:
    st.error(f"Pilih maksimal {MAX_FILES} file dalam satu kali proses.")
    st.stop()

if sum(uploaded.size for uploaded in uploaded_files) > MAX_TOTAL_UPLOAD_BYTES:
    st.error("Total ukuran semua file melebihi batas 100 MB per proses.")
    st.stop()

valid_files: list[tuple[str, bytes, int]] = []
used_names: dict[str, int] = {}
for uploaded in uploaded_files:
    data = uploaded.getvalue()
    if len(data) > MAX_UPLOAD_BYTES:
        st.error(f"{uploaded.name}: melebihi batas 25 MB.")
        continue
    if not data.startswith(b"%PDF"):
        st.error(f"{uploaded.name}: file bukan PDF yang valid.")
        continue
    page_count, error = _read_pdf_info(data)
    if error:
        st.error(f"{uploaded.name}: {error}")
        continue
    base_name = uploaded.name
    used_names[base_name] = used_names.get(base_name, 0) + 1
    occurrence = used_names[base_name]
    if occurrence > 1:
        path = Path(base_name)
        base_name = f"{path.stem} ({occurrence}){path.suffix}"
    valid_files.append((base_name, data, page_count or 0))

if not valid_files:
    st.warning("Tidak ada PDF valid yang dapat diproses.")
    st.stop()

file_names = [name for name, _, _ in valid_files]
selected_name = st.selectbox("Dokumen aktif", file_names)
selected_file = next(item for item in valid_files if item[0] == selected_name)
selected_key = _file_key(selected_file[1], use_ocr, ocr_languages)
documents: dict[str, dict[str, Any]] = st.session_state.setdefault("documents", {})
active_keys = {_file_key(data, use_ocr, ocr_languages) for _, data, _ in valid_files}
for old_key in list(documents):
    if old_key not in active_keys:
        del documents[old_key]
selected_doc = documents.setdefault(
    selected_key,
    {"source": None, "translated": None, "edited": None, "error": None, "signature": None},
)

try:
    if selected_doc["source"] is None:
        with st.spinner("Mengekstrak teks dan struktur dokumen..."):
            selected_doc["source"] = _normalise_blocks(_extract_cached(selected_file[1], use_ocr, ocr_languages))
except Exception as exc:
    st.error(f"Ekstraksi gagal: {type(exc).__name__}: {exc}")
    st.stop()

source_blocks = selected_doc["source"]
if not source_blocks:
    st.error("Tidak ada teks yang dapat diekstrak. Aktifkan OCR jika PDF berisi halaman hasil scan.")
    st.stop()
source_chars = sum(len(block.get("text", "")) for block in source_blocks)
if source_chars > MAX_TEXT_CHARS:
    st.error("Dokumen melebihi batas 750.000 karakter.")
    st.stop()

pages_found = {block.get("page") for block in source_blocks if block.get("page") is not None}
metrics = st.columns(4)
metrics[0].metric("Halaman PDF", selected_file[2])
metrics[1].metric("Halaman berteks", len(pages_found))
metrics[2].metric("Blok teks", len(source_blocks))
metrics[3].metric("Karakter", f"{source_chars:,}")

with st.expander("Teks sumber", expanded=False):
    st.text_area("Teks sumber", _preview(source_blocks), height=260, disabled=True, label_visibility="collapsed")

with st.expander("Glossary opsional", expanded=False):
    glossary_raw = st.text_area(
        "Satu istilah per baris: istilah sumber = istilah tujuan",
        placeholder="OpenAI = OpenAI\nmachine learning = pembelajaran mesin",
        help="Pencocokan istilah tidak membedakan huruf besar/kecil. Glossary berlaku untuk terjemahan berikutnya.",
    )
try:
    glossary = _parse_glossary(glossary_raw)
    glossary_valid = True
except ValueError as exc:
    glossary = {}
    glossary_valid = False
    st.error(str(exc))

current_signature = _translation_signature()
if selected_doc.get("signature") != current_signature:
    selected_doc["translated"] = None
    selected_doc["edited"] = None
    selected_doc["error"] = None

if provider == "google":
    consent = st.checkbox("Saya setuju mengirim teks PDF ke Google Translate untuk diterjemahkan.")
else:
    consent = st.checkbox("Saya mengizinkan pengiriman teks PDF ke server LibreTranslate yang dikonfigurasi.")

translate_selected = st.button(
    "Terjemahkan dokumen aktif", type="primary", disabled=(not consent or not glossary_valid)
)
translate_all = st.button(
    "Terjemahkan semua PDF yang valid", disabled=(not consent or not glossary_valid)
)

if translate_selected or translate_all:
    chosen_files = [selected_file] if translate_selected else valid_files
    progress = st.progress(0, text="Menyiapkan terjemahan...")
    status = st.empty()
    failed_documents = []
    for file_index, (name, data, page_count) in enumerate(chosen_files):
        key = _file_key(data, use_ocr, ocr_languages)
        doc_state = documents.setdefault(
            key,
            {"source": None, "translated": None, "edited": None, "error": None, "signature": None},
        )
        try:
            if doc_state["source"] is None:
                doc_state["source"] = _normalise_blocks(_extract_cached(data, use_ocr, ocr_languages))
            blocks = doc_state["source"]
            char_count = sum(len(block.get("text", "")) for block in blocks)
            if not blocks:
                raise ValueError("Tidak ada teks. Coba aktifkan OCR untuk halaman hasil scan.")
            if char_count > MAX_TEXT_CHARS:
                raise ValueError("Melebihi batas 750.000 karakter.")

            def update_progress(done: int, total: int, *, base: int = file_index, count: int = len(chosen_files)) -> None:
                local = done / total if total else 0.0
                overall = (base + local) / count
                progress.progress(min(overall, 1.0), text=f"{name}: batch {done}/{total}")

            provider_target = (
                "zh" if provider == "libretranslate" and target_lang == "zh-CN" else target_lang
            )
            doc_state["translated"] = _normalise_blocks(
                translate_content(
                    blocks,
                    source_lang,
                    provider_target,
                    provider=provider,
                    libretranslate_url=libretranslate_url or None,
                    api_key=api_key or None,
                    glossary=glossary,
                    progress_callback=update_progress,
                )
            )
            doc_state["edited"] = _preview(doc_state["translated"])
            doc_state["error"] = None
            doc_state["signature"] = current_signature
        except Exception as exc:
            doc_state["error"] = f"{type(exc).__name__}: {exc}"
            failed_documents.append(name)
        status.write(f"Selesai memproses {file_index + 1}/{len(chosen_files)} dokumen.")
    progress.progress(1.0, text="Pemrosesan selesai")
    if failed_documents:
        st.warning("Sebagian dokumen gagal diproses: " + ", ".join(failed_documents))

if selected_doc.get("error"):
    st.error(f"Terjemahan gagal: {selected_doc['error']}")

translated_blocks = selected_doc.get("translated")
if translated_blocks:
    failed_blocks = [block for block in translated_blocks if block.get("translation_error")]
    if failed_blocks:
        st.warning(f"{len(failed_blocks)} blok tidak berhasil diterjemahkan dan tetap berisi teks sumber.")
        with st.expander("Detail blok gagal"):
            for block in failed_blocks:
                st.write(f"Halaman {block.get('page', '?')}: {block.get('translation_error')}")

    source_preview_col, translated_preview_col = st.columns(2)
    with source_preview_col:
        st.text_area(
            "Teks sumber",
            value=_preview(source_blocks),
            height=360,
            disabled=True,
            key=f"source-{selected_key}",
        )
    with translated_preview_col:
        edited = st.text_area(
            "Terjemahan (dapat diedit)",
            value=selected_doc.get("edited") or _preview(translated_blocks),
            height=360,
            key=f"translated-{selected_key}-{current_signature}",
        )
    selected_doc["edited"] = edited

    export_blocks = _blocks_from_edited_text(selected_doc.get("edited", edited), translated_blocks)
    base = _safe_name(selected_name)
    export_cols = st.columns(5)
    export_cols[0].download_button("Unduh TXT", _preview(export_blocks).encode("utf-8"), f"{base}_translated.txt", "text/plain")
    export_cols[1].download_button(
        "Unduh DOCX", create_docx(export_blocks).getvalue(), f"{base}_translated.docx",
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    )
    export_cols[2].download_button("Unduh JSON", content_to_json(export_blocks).encode("utf-8"), f"{base}_translated.json", "application/json")
    try:
        pdf_export = create_pdf(export_blocks).getvalue()
        export_cols[3].download_button(
            "Unduh PDF", pdf_export, f"{base}_translated.pdf", "application/pdf"
        )
    except Exception as exc:
        export_cols[3].warning(f"Ekspor PDF gagal: {exc}")

    completed_exports = []
    for name, data, _ in valid_files:
        state = documents.get(_file_key(data, use_ocr, ocr_languages), {})
        if state.get("translated") and state.get("signature") == current_signature:
            completed_exports.append((name, _blocks_from_edited_text(state.get("edited") or _preview(state["translated"]), state["translated"])))
    if len(completed_exports) > 1:
        export_cols[4].download_button(
            f"Unduh semua ({len(completed_exports)}) ZIP", _make_zip(completed_exports),
            "translated_documents.zip", "application/zip",
        )
