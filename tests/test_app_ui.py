"""Streamlit workflow checks using synthetic PDFs and a deterministic provider."""

from __future__ import annotations

from io import BytesIO
from pathlib import Path

from reportlab.pdfgen import canvas
from streamlit.testing.v1 import AppTest

import translator_utils


def _pdf(text: str) -> bytes:
    buffer = BytesIO()
    document = canvas.Canvas(buffer)
    document.drawString(72, 720, text)
    document.save()
    return buffer.getvalue()


def test_multi_pdf_translation_requires_consent_and_exposes_exports(monkeypatch):
    calls = []

    def fake_translate(blocks, source_lang="auto", target_lang="id", progress_callback=None, **kwargs):
        calls.append((source_lang, target_lang, kwargs.get("provider")))
        if progress_callback:
            progress_callback(0, len(blocks))
        result = []
        for block in blocks:
            translated = dict(block)
            translated["text"] = "translated: " + translated["text"]
            result.append(translated)
        if progress_callback:
            progress_callback(len(blocks), len(blocks))
        return result

    monkeypatch.setattr(translator_utils, "translate_content", fake_translate)
    app = AppTest.from_file(Path(__file__).resolve().parents[1] / "app.py").run()
    app.file_uploader[0].set_value(
        [
            ("first.pdf", _pdf("First document"), "application/pdf"),
            ("second.pdf", _pdf("Second document"), "application/pdf"),
        ]
    ).run()

    translate_all = next(
        button for button in app.button if button.label == "Terjemahkan semua PDF yang valid"
    )
    assert translate_all.disabled
    next(box for box in app.checkbox if "setuju mengirim" in box.label).check().run()
    next(button for button in app.button if button.label == "Terjemahkan semua PDF yang valid").click().run()

    assert not app.exception, [str(error) for error in app.exception]
    assert len(calls) == 2
    download_labels = [button.label for button in app.get("download_button")]
    assert "Unduh TXT" in download_labels
    assert "Unduh DOCX" in download_labels
    assert "Unduh JSON" in download_labels
    assert "Unduh PDF" in download_labels
    assert any("Unduh semua" in label for label in download_labels)
