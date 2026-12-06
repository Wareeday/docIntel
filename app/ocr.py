"""Document -> physical lines with page, line number, confidence and bounding box.

* Born-digital PDFs: text layer via pdfplumber (MIT) - exact, confidence 1.0
* Scanned PDFs / images: pypdfium2 renders the page, Tesseract OCR reads it, per-line confidence kept
All bounding boxes are normalised to 0..1 with the origin at the top-left, so the UI can highlight
evidence at any zoom level.
"""
from __future__ import annotations

import io
from dataclasses import dataclass, field
from pathlib import Path

from .config import settings


@dataclass
class OcrLine:
    text: str
    bbox: tuple[float, float, float, float]
    conf: float
    source: str  # 'native' | 'ocr'


@dataclass
class OcrPage:
    number: int
    aspect: float                       # page height / width
    lines: list[OcrLine] = field(default_factory=list)


class UnsupportedDocument(ValueError):
    pass


def _native_lines(page) -> list[OcrLine]:
    W, H = float(page.width), float(page.height)
    out = []
    for ln in page.extract_text_lines(strip=True, return_chars=False):
        text = " ".join(ln["text"].split())
        if text:
            out.append(OcrLine(text, (ln["x0"] / W, ln["top"] / H, ln["x1"] / W, ln["bottom"] / H), 1.0, "native"))
    return out


def _ocr_image(img) -> list[OcrLine]:
    import pytesseract
    from PIL import ImageOps

    img = ImageOps.autocontrast(img.convert("L"))
    W, H = img.size
    d = pytesseract.image_to_data(img, lang=settings.ocr_lang, output_type=pytesseract.Output.DICT)
    groups: dict[tuple, list] = {}
    for i, raw in enumerate(d["text"]):
        t, c = raw.strip(), float(d["conf"][i])
        if not t or c < 0:
            continue
        key = (d["block_num"][i], d["par_num"][i], d["line_num"][i])
        groups.setdefault(key, []).append((t, c, d["left"][i], d["top"][i], d["width"][i], d["height"][i]))

    lines = []
    for words in groups.values():                       # dict keeps Tesseract's reading order
        x0 = min(w[2] for w in words)
        y0 = min(w[3] for w in words)
        x1 = max(w[2] + w[4] for w in words)
        y1 = max(w[3] + w[5] for w in words)
        lines.append(OcrLine(" ".join(w[0] for w in words), (x0 / W, y0 / H, x1 / W, y1 / H),
                             sum(w[1] for w in words) / len(words) / 100.0, "ocr"))
    return lines


def _parse_pdf(path: Path) -> list[OcrPage]:
    import pdfplumber
    import pypdfium2 as pdfium

    pages: list[OcrPage] = []
    raster = None
    try:
        with pdfplumber.open(str(path)) as pdf:
            if len(pdf.pages) > settings.max_pages:
                raise UnsupportedDocument(f"PDF has {len(pdf.pages)} pages (limit {settings.max_pages})")
            for i, page in enumerate(pdf.pages, start=1):
                lines = _native_lines(page)
                if sum(len(l.text) for l in lines) < settings.ocr_min_native_chars:   # scanned page
                    raster = raster or pdfium.PdfDocument(str(path))
                    img = raster[i - 1].render(scale=settings.ocr_dpi / 72.0).to_pil()
                    lines = _ocr_image(img)
                pages.append(OcrPage(i, float(page.height) / float(page.width), lines))
    finally:
        if raster is not None:
            raster.close()
    return pages


def _parse_image(path: Path) -> list[OcrPage]:
    from PIL import Image

    with Image.open(path) as img:
        img.load()
        return [OcrPage(1, img.height / img.width, _ocr_image(img))]


def parse_file(path: Path) -> list[OcrPage]:
    return _parse_pdf(path) if path.suffix.lower() == ".pdf" else _parse_image(path)


def render_page_png(path: Path, page_no: int, scale: float = 2.0) -> bytes:
    """PNG of one page for the evidence viewer."""
    if path.suffix.lower() == ".pdf":
        import pypdfium2 as pdfium

        pdf = pdfium.PdfDocument(str(path))
        try:
            img = pdf[page_no - 1].render(scale=scale).to_pil()
        finally:
            pdf.close()
    else:
        from PIL import Image

        img = Image.open(path).convert("RGB")
        img.thumbnail((1800, 2600))
    buf = io.BytesIO()
    img.convert("RGB").save(buf, "PNG", optimize=True)
    return buf.getvalue()
