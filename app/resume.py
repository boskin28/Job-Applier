"""Resume text extraction.

Pulls plain text from an uploaded resume so the AI can learn about the
candidate. Supports PDF (text layer), DOCX, and TXT. Raises NoReadableText
when a file has no extractable text — most commonly a scanned/image-only PDF
that would need OCR.
"""
from __future__ import annotations

import io

# A real resume has well over this many characters of text; anything less
# means the file is effectively empty (e.g. a scanned image with no text layer).
_MIN_CHARS = 30


class NoReadableText(ValueError):
    """Raised when an uploaded document yields no usable text."""


def extract_text(data: bytes, suffix: str) -> str:
    suffix = suffix.lower()
    if suffix == ".pdf":
        text = _from_pdf(data)
        hint = ("This PDF has no readable text — it looks like a scanned image. "
                "Export or save a text-based PDF (or upload a .docx/.txt) and try again.")
    elif suffix == ".docx":
        text = _from_docx(data)
        hint = "Could not read any text from this Word document."
    elif suffix in (".txt", ".text"):
        text = data.decode("utf-8", errors="replace")
        hint = "This text file appears to be empty."
    else:
        raise NoReadableText(f"Unsupported file type '{suffix}'. Upload a PDF, DOCX, or TXT.")

    if len(text.strip()) < _MIN_CHARS:
        raise NoReadableText(hint)
    return text.strip()


def _from_pdf(data: bytes) -> str:
    from pypdf import PdfReader
    try:
        reader = PdfReader(io.BytesIO(data))
    except Exception as exc:
        raise NoReadableText(f"Could not open this PDF ({exc}).") from exc
    if reader.is_encrypted:
        try:
            reader.decrypt("")  # try empty password
        except Exception:
            raise NoReadableText("This PDF is password-protected. Upload an unlocked copy.")
    parts = []
    for page in reader.pages:
        try:
            parts.append(page.extract_text() or "")
        except Exception:
            continue
    return "\n".join(parts)


def _from_docx(data: bytes) -> str:
    import docx
    doc = docx.Document(io.BytesIO(data))
    lines = [p.text for p in doc.paragraphs]
    for table in doc.tables:
        for row in table.rows:
            lines.append("\t".join(c.text for c in row.cells))
    return "\n".join(lines)
