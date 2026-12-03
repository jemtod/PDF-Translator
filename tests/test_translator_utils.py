"""Focused regression tests for the PDF translation pipeline.

The application talks to a network translation service in production. These
tests replace that service with small deterministic fakes so they are safe to
run offline and do not spend provider quota.
"""

from __future__ import annotations

import io

import pytest

pytest.importorskip("pdfplumber")
pytest.importorskip("deep_translator")
pytest.importorskip("docx")

import translator_utils as utils


class _FakePage:
    def __init__(self, words):
        self.words = words
        self.calls = []

    def extract_words(self, **kwargs):
        self.calls.append(kwargs)
        return list(self.words)


class _FakePdf:
    def __init__(self, pages):
        self.pages = pages

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


def test_extraction_groups_lines_and_keeps_font_and_page_metadata(monkeypatch):
    page = _FakePage(
        [
            {"text": "Heading", "top": 10, "x0": 40, "x1": 100, "size": 18},
            {"text": "body", "top": 30, "x0": 40, "x1": 70, "size": 10},
            {"text": "text", "top": 30.5, "x0": 75, "x1": 100, "size": 10},
        ]
    )
    monkeypatch.setattr(utils.pdfplumber, "open", lambda _: _FakePdf([page]))

    blocks = utils.extract_text_from_pdf(io.BytesIO(b"pdf"))

    assert [block["text"] for block in blocks] == ["Heading", "body text"]
    assert blocks[0]["size"] == 18
    assert blocks[1]["size"] == 10
    assert blocks[0].get("page", 1) == 1
    assert "extra_attrs" in page.calls[0]
    assert "size" in page.calls[0]["extra_attrs"]


def test_long_block_does_not_create_an_empty_translation_request(monkeypatch):
    calls = []

    class FakeTranslator:
        def __init__(self, **kwargs):
            pass

        def translate(self, text):
            calls.append(text)
            return "translated:" + text

    monkeypatch.setattr(utils, "GoogleTranslator", FakeTranslator)
    source = "x" * 4_500

    result = utils.translate_content([{"text": source, "size": 10}])

    assert calls
    assert all(call for call in calls)
    assert result[0]["text"].startswith("translated:")


def test_separator_text_is_not_lost(monkeypatch):
    class FakeTranslator:
        def __init__(self, **kwargs):
            pass

        def translate(self, text):
            return text.replace("hello", "hola")

    monkeypatch.setattr(utils, "GoogleTranslator", FakeTranslator)
    blocks = [
        {"text": "hello ||| literal marker", "size": 10},
        {"text": "hello again", "size": 10},
    ]

    result = utils.translate_content(blocks)

    assert result[0]["text"] == "hola ||| literal marker"
    assert result[1]["text"] == "hola again"


def test_failed_batch_keeps_source_text_when_fallback_also_fails(monkeypatch):
    class FailingTranslator:
        def __init__(self, **kwargs):
            pass

        def translate(self, text):
            raise RuntimeError("offline")

    monkeypatch.setattr(utils, "GoogleTranslator", FailingTranslator)
    source = [{"text": "keep this text", "size": 10}]

    result = utils.translate_content(source, max_retries=1, retry_delay=0)

    assert result[0]["text"] == source[0]["text"]


def test_partial_failure_keeps_only_failed_source_block(monkeypatch):
    class PartialTranslator:
        def __init__(self, **kwargs):
            pass

        def translate(self, text):
            if "bad block" in text:
                raise RuntimeError("provider unavailable")
            return text.replace("good block", "translated block")

    monkeypatch.setattr(utils, "GoogleTranslator", PartialTranslator)
    result = utils.translate_content(
        [{"text": "good block", "size": 10}, {"text": "bad block", "size": 10}],
        retry_delay=0,
    )

    assert result[0]["text"] == "translated block"
    assert result[1]["text"] == "bad block"
    assert result[1]["translation_error"] == "provider unavailable"


def test_long_text_split_keeps_sentence_punctuation():
    source = ("A sentence. " * 20).strip()
    chunks = utils._split_long_text(source, 100)

    assert " ".join(chunks) == source


def test_glossary_terms_are_restored_as_requested():
    class EchoTranslator:
        def translate(self, text):
            return text.replace("translate", "terjemahkan")

    result = utils.translate_content(
        [{"text": "Please translate machine learning."}],
        translator=EchoTranslator(),
        glossary={"machine learning": "pembelajaran mesin"},
    )

    assert result[0]["text"] == "Please terjemahkan pembelajaran mesin."


def test_docx_export_marks_larger_font_as_heading():
    output = utils.create_docx(
        [
            {"text": "Document title", "size": 18},
            {"text": "A paragraph", "size": 10},
        ]
    )

    from docx import Document

    document = Document(output)
    assert document.paragraphs[0].text == "Document title"
    assert document.paragraphs[0].style.name.startswith("Heading")
    assert document.paragraphs[1].text == "A paragraph"


def test_pdf_export_supports_cjk_text():
    output = utils.create_pdf([{"text": "中文 日本語 한국어", "page": 1, "size": 12}])

    assert output.getvalue().startswith(b"%PDF-")
