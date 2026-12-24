"""Extractors against real files built in-memory — they guard upgrades of the parsing libraries.

pypdf, python-docx and openpyxl/pandas parse untrusted uploads, so they must be kept current;
these tests are what makes bumping them safe. Images go to the tesseract binary, stubbed here.
"""

import io
import struct
import subprocess
import zlib

import pytest

from app.services.processing import extractors
from app.services.processing.extractors import get_extractor


def _pdf(*pages, compress=False):
    """A minimal, valid PDF, one page per argument, one text line per entry (correct xref offsets)."""
    kids = " ".join(f"{4 + 2 * i} 0 R" for i in range(len(pages)))
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        f"<< /Type /Pages /Kids [{kids}] /Count {len(pages)} >>".encode(),
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    for i, lines in enumerate(pages):
        ops = ["BT /F1 12 Tf 72 720 Td 14 TL"]
        for n, line in enumerate(lines):
            ops.append(f"({line}) Tj" if n == 0 else f"T* ({line}) Tj")
        ops.append("ET")
        stream = "\n".join(ops).encode()
        filters = b""
        if compress:
            stream, filters = zlib.compress(stream), b" /Filter /FlateDecode"
        objects.append(
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            b"/Resources << /Font << /F1 3 0 R >> >> /Contents " + str(5 + 2 * i).encode() + b" 0 R >>"
        )
        objects.append(
            b"<< /Length " + str(len(stream)).encode() + filters + b" >>\nstream\n" + stream + b"\nendstream"
        )
    out = io.BytesIO()
    out.write(b"%PDF-1.4\n")
    offsets = []
    for n, body in enumerate(objects, start=1):
        offsets.append(out.tell())
        out.write(f"{n} 0 obj\n".encode() + body + b"\nendobj\n")
    xref = out.tell()
    out.write(f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode())
    for off in offsets:
        out.write(f"{off:010d} 00000 n \n".encode())
    out.write(f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode())
    return out.getvalue()


def test_pdf_text_and_page_count():
    result = get_extractor("pdf").extract(_pdf(["Invoice 42", "Total due 1,250 USD"]))
    assert "Invoice 42" in result.text
    assert "Total due 1,250 USD" in result.text
    assert result.metadata == {"page_count": 1}
    assert len(result.pages) == 1


def test_pdf_compressed_pages_stay_in_order_including_a_blank_one():
    data = _pdf(["First page"], [], ["Third page"], compress=True)
    result = get_extractor("pdf").extract(data)
    assert result.pages == ["First page", "", "Third page"]
    assert result.text == "First page\n\n\n\nThird page"
    assert result.metadata == {"page_count": 3}


def test_pdf_rejects_garbage():
    with pytest.raises(Exception):
        get_extractor("pdf").extract(b"not a pdf at all")


def test_docx_paragraphs_skip_blank_lines():
    from docx import Document

    doc = Document()
    doc.add_paragraph("Refund policy")
    doc.add_paragraph("   ")
    doc.add_paragraph("Refunds within 30 days.")
    buf = io.BytesIO()
    doc.save(buf)
    assert get_extractor("docx").extract(buf.getvalue()).text == "Refund policy\n\nRefunds within 30 days."


def test_xlsx_every_sheet_as_key_value_rows():
    from openpyxl import Workbook

    wb = Workbook()
    ws = wb.active
    ws.title = "Prices"
    ws.append(["sku", "price"])
    ws.append(["A-1", 9.5])
    wb.create_sheet("Notes").append(["note"])
    wb["Notes"].append(["ships in 2 days"])
    buf = io.BytesIO()
    wb.save(buf)
    text = get_extractor("xlsx").extract(buf.getvalue()).text
    assert "## Sheet: Prices" in text and "sku: A-1 | price: 9.5" in text
    assert "## Sheet: Notes" in text and "note: ships in 2 days" in text


def test_csv_rows_drop_empty_cells():
    result = get_extractor("csv").extract(b"name,city\nAda,London\nBob,\n")
    assert result.text == "name: Ada | city: London\nname: Bob"
    assert result.metadata == {"rows": 2, "columns": ["name", "city"]}


def test_html_strips_scripts_and_chrome():
    html = (b"<html><head><title>Docs</title><script>evil()</script></head>"
            b"<body><nav>menu</nav><p>Real content</p><footer>(c)</footer></body></html>")
    result = get_extractor("html").extract(html)
    assert "Real content" in result.text
    assert not any(s in result.text for s in ("evil()", "menu", "(c)"))
    assert result.metadata == {"title": "Docs"}


def _png(width, height):
    ihdr = struct.pack(">II", width, height) + b"\x08\x02\x00\x00\x00"
    return b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR" + ihdr + b"\x00\x00\x00\x00"


def _jpeg(width, height, sof=0xC0, before=b""):
    app0 = b"\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00"
    frame = bytes([0xFF, sof]) + b"\x00\x0b\x08" + struct.pack(">HH", height, width) + b"\x01\x01\x11\x00"
    return b"\xff\xd8" + app0 + before + frame + b"\xff\xd9"


def _webp(chunk, payload):
    body = b"WEBP" + chunk + struct.pack("<I", len(payload)) + payload
    return b"RIFF" + struct.pack("<I", len(body)) + body


def _webp_lossy(width, height):
    return _webp(b"VP8 ", b"\x00\x00\x00\x9d\x01\x2a" + struct.pack("<HH", width, height))


def _webp_lossless(width, height):
    return _webp(b"VP8L", b"\x2f" + struct.pack("<I", (width - 1) | (height - 1) << 14))


def _webp_extended(width, height):
    return _webp(b"VP8X", bytes(4) + (width - 1).to_bytes(3, "little") + (height - 1).to_bytes(3, "little"))


@pytest.fixture
def tesseract(monkeypatch):
    """Stub the subprocess call (the binary is in the Docker image, not in CI) and record it."""
    calls = []

    def run(cmd, **kwargs):
        calls.append((cmd, kwargs))
        return subprocess.CompletedProcess(cmd, 0, stdout=b"  scanned text \n\x0c", stderr=b"")

    monkeypatch.setattr(subprocess, "run", run)
    return calls


@pytest.mark.parametrize(
    "data, image_format",
    [
        (_png(64, 32), "PNG"),
        (_jpeg(64, 32), "JPEG"),
        (_jpeg(64, 32, sof=0xC2), "JPEG"),  # progressive
        (_webp_lossy(64, 32), "WEBP"),
        (_webp_lossy(64 | 0x4000, 32 | 0x8000), "WEBP"),  # scaling bits are not part of the size
        (_webp_lossless(64, 32), "WEBP"),
        (_webp_extended(64, 32), "WEBP"),
    ],
)
def test_image_text_and_metadata(tesseract, data, image_format):
    result = get_extractor("image").extract(data)
    assert result.text == "scanned text"
    assert result.metadata == {"width": 64, "height": 32, "format": image_format}
    [(cmd, kwargs)] = tesseract
    assert cmd == ["tesseract", "stdin", "stdout"]
    assert kwargs == {
        "input": data,
        "capture_output": True,
        "timeout": extractors.TESSERACT_TIMEOUT_SECONDS,
        "check": True,
    }


@pytest.mark.parametrize(
    "data",
    [
        _webp(b"VP8X", b"\x10\x00\x00\x00" + (63).to_bytes(3, "little") + (31).to_bytes(3, "little")),
        _webp(b"VP8L", b"\x2f" + struct.pack("<I", 63 | 31 << 14 | 1 << 28)),
    ],
)
def test_transparent_webp_is_converted_to_png_before_ocr(tesseract, data):
    result = get_extractor("image").extract(data)
    assert result.metadata == {"width": 64, "height": 32, "format": "WEBP"}
    (convert, converted), (ocr, scanned) = tesseract
    assert convert == extractors._WEBP_TO_PNG and converted["input"] == data
    # The stub returns the same bytes for both commands: OCR must get the converter's output.
    assert ocr == ["tesseract", "stdin", "stdout"] and scanned["input"] != data


@pytest.mark.parametrize(
    "data",
    [
        _png(20_000, 10_000),
        _jpeg(20_000, 10_000),
        _webp_extended(20_000, 10_000),
        # FF 00 is not a segment: skipping it by "length" would jump over the real frame header
        # (20000x10000) and read the small one behind it, which the decoder never uses first.
        _jpeg(1, 1, before=b"\xff\x00\x00\x0f\xff\xc0\x00\x0b\x08\x27\x10\x4e\x20\x01\x01\x11\x00"),
    ],
)
def test_image_over_the_pixel_limit_never_reaches_tesseract(tesseract, data):
    with pytest.raises(ValueError, match="pixel limit"):
        get_extractor("image").extract(data)
    assert tesseract == []


@pytest.mark.parametrize(
    "data",
    [
        b"",
        b"/etc/passwd\n",  # tesseract would read this as a list of files
        b"GIF89a\x40\x00\x20\x00",
        _png(0, 32),
        _png(64, 32)[:20],
        _jpeg(64, 32)[:24],
        _webp_lossy(64, 32)[:27],
    ],
)
def test_image_rejects_unreadable_data(tesseract, data):
    with pytest.raises(ValueError, match="Not a readable"):
        get_extractor("image").extract(data)
    assert tesseract == []


@pytest.mark.parametrize(
    "error, message",
    [
        (subprocess.CalledProcessError(1, "tesseract", stderr=b"bad image"), "exited with 1: bad image"),
        (subprocess.TimeoutExpired("tesseract", 300), "exceeded"),
        (FileNotFoundError("tesseract"), "not installed"),
    ],
)
def test_image_ocr_failures_raise(monkeypatch, error, message):
    def run(cmd, **kwargs):
        raise error

    monkeypatch.setattr(subprocess, "run", run)
    with pytest.raises(RuntimeError, match=message):
        get_extractor("image").extract(_png(64, 32))


def test_unknown_type_has_no_extractor():
    assert get_extractor("exe") is None
