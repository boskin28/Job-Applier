"""Tests for resume text extraction (app/resume.py).

Covers all three formats plus the critical "no readable text" error path that
catches scanned-image PDFs. reportlab is a test-only dependency used to mint
the PDF fixtures (a text PDF and a text-less / image-only PDF).

Run from the project root:
    .\\venv\\Scripts\\python.exe tests\\run_resume_test.py
"""
import io
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import resume


def _text_pdf() -> bytes:
    from reportlab.pdfgen import canvas
    buf = io.BytesIO()
    c = canvas.Canvas(buf)
    for i, line in enumerate([
        "Jane Doe", "Senior Embedded Firmware Engineer",
        "Experience: 8 years writing C and Rust for ARM Cortex-M devices.",
        "Skills: RTOS, I2C, SPI, low-power design.",
    ]):
        c.drawString(72, 760 - i * 24, line)
    c.showPage()
    c.save()
    return buf.getvalue()


def _scanned_pdf() -> bytes:
    """A PDF with graphics but NO text layer — simulates a scanned resume."""
    from reportlab.pdfgen import canvas
    buf = io.BytesIO()
    c = canvas.Canvas(buf)
    c.rect(72, 600, 400, 120, fill=1)  # just a filled box, no drawString
    c.showPage()
    c.save()
    return buf.getvalue()


def _docx() -> bytes:
    import docx
    buf = io.BytesIO()
    d = docx.Document()
    d.add_paragraph("Jane Doe — Embedded Firmware Engineer")
    d.add_paragraph("Worked on motor-control firmware and sensor fusion.")
    d.save(buf)
    return buf.getvalue()


def expect_ok(label, data, suffix, must_contain):
    text = resume.extract_text(data, suffix)
    assert must_contain.lower() in text.lower(), f"{label}: '{must_contain}' not in extracted text"
    print(f"OK   {label}: extracted {len(text.split())} words")


def expect_error(label, data, suffix):
    try:
        resume.extract_text(data, suffix)
    except resume.NoReadableText as exc:
        print(f"OK   {label}: rejected — {str(exc)[:60]}…")
        return
    raise AssertionError(f"{label}: expected NoReadableText, got text")


# Happy paths
expect_ok("text PDF", _text_pdf(), ".pdf", "firmware")
expect_ok("DOCX", _docx(), ".docx", "sensor fusion")
expect_ok("TXT", b"Jane Doe, embedded engineer with RTOS experience.", ".txt", "RTOS")

# Error paths
expect_error("scanned/image-only PDF", _scanned_pdf(), ".pdf")
expect_error("empty TXT", b"   \n  ", ".txt")
expect_error("unsupported type", b"whatever", ".rtf")

print("PASS — extraction works for PDF/DOCX/TXT; scanned PDF correctly rejected")
