"""Test Monobank PDF statement parsing, including real multi-page PDFs and CMS envelopes."""

from datetime import date
from pathlib import Path

import pymupdf
import pytest

from monobank_parser import (
    is_pdf_bytes,
    parse_pdf,
    parse_statement,
    parse_statement_pdf_bytes,
)
from monobank_parser.pdf import MAX_PDF_PAGES, extract_cms_pdf_bytes

SYNTHETIC_IBAN = "UA" + "0" * 27

_HEADER_LINES = [
    "АТ «УНІВЕРСАЛ БАНК»",
    "Рух коштів по картці від 15.12.2026р.",
    "Клієнт: DEMO CLIENT",
    f"Рахунок: {SYNTHETIC_IBAN}",
    "Період: 01.12.2026 - 15.12.2026",
    "Кредитний ліміт (станом на 15.12.2026): 80 000.00 UAH",
    "Заборгованість (станом на 15.12.2026): 0.00 UAH",
    "Баланс на початок періоду: 1 000.00 UAH",
    "Баланс на кінець періоду: 1 408.00 UAH",
    "Сума витрат за період: 92.00 UAH",
    "Сума зарахувань за період: 500.00 UAH",
]

_TABLE_HEADER = [
    "Дата i час<br>операції",
    "Деталі<br>операції",
    "MCC",
    "Сума в валюті<br>картки (UAH)",
    "Сума в валюті<br>операції",
    "Валюта",
    "Курс",
    "Сума комісій<br>(UAH)",
    "Сума кешбеку/<br>миль",
    "Залишок після<br>операції",
]

_PAGE1_ROW = [
    "14.12.2026<br>09:47:37",
    "DEMO<br>MULTILINE SHOP",
    "5411",
    "-92.00",
    "-92.00",
    "UAH",
    "—",
    "0.00",
    "0.69",
    "1 408.00",
]

_PAGE2_ROW = [
    "02.12.2026<br>10:00:00",
    "DEMO INCOME",
    "4829",
    "500.00",
    "500.00",
    "UAH",
    "—",
    "0.00",
    "0.00",
    "1 500.00",
]


def _draw_grid_table(page: pymupdf.Page, top_y: float, rows: list[list[str]]) -> None:
    """Draw a bordered 10-column table so PyMuPDF find_tables extracts exact cells."""
    col_widths = [85.0, 120.0, 45.0, 80.0, 80.0, 50.0, 55.0, 75.0, 80.0, 85.0]
    row_height = 42.0
    left_x = 20.0
    for row_idx, row in enumerate(rows):
        y0 = top_y + row_idx * row_height
        y1 = y0 + row_height
        x0 = left_x
        for cell_html, width in zip(row, col_widths, strict=True):
            rect = pymupdf.Rect(x0, y0, x0 + width, y1)
            page.draw_rect(rect, color=(0, 0, 0), width=0.8)
            inner = pymupdf.Rect(x0 + 2, y0 + 2, x0 + width - 2, y1 - 2)
            page.insert_htmlbox(
                inner,
                f"<div style='font-size:7pt; line-height:1.1;'>{cell_html}</div>",
            )
            x0 += width


def _build_multipage_pdf(
    *,
    page1_rows: list[list[str]] | None = None,
    page2_rows: list[list[str]] | None = None,
    page2_header: list[str] | None = None,
) -> bytes:
    """Generate a real two-page Monobank-style PDF with repeated headers and wrapped cells."""
    doc = pymupdf.open()
    page1 = doc.new_page(width=842, height=595)
    header_html = "<br>".join(_HEADER_LINES)
    page1.insert_htmlbox(
        pymupdf.Rect(20, 15, 820, 185),
        f"<div style='font-size:8pt; line-height:1.2;'>{header_html}</div>",
    )
    _draw_grid_table(page1, 195.0, [_TABLE_HEADER, *(page1_rows or [_PAGE1_ROW])])

    page2 = doc.new_page(width=842, height=595)
    _draw_grid_table(
        page2,
        40.0,
        [page2_header or _TABLE_HEADER, *(page2_rows or [_PAGE2_ROW])],
    )

    pdf_bytes = bytes(doc.tobytes())
    doc.close()
    return pdf_bytes


def _der_len(length: int) -> bytes:
    """Encode an ASN.1 DER definite length."""
    if length < 0x80:
        return bytes([length])
    encoded = length.to_bytes((length.bit_length() + 7) // 8, "big")
    return bytes([0x80 | len(encoded)]) + encoded


def _der_tlv(tag: int, value: bytes) -> bytes:
    """Encode a definite-length DER TLV element."""
    return bytes([tag]) + _der_len(len(value)) + value


def _ber_indef(tag: int, value: bytes) -> bytes:
    """Encode an indefinite-length BER TLV element."""
    return bytes([tag, 0x80]) + value + b"\x00\x00"


def _wrap_cms_der(pdf_bytes: bytes) -> bytes:
    """Wrap PDF bytes in a definite-length DER CMS SignedData envelope."""
    oid_signed_data = _der_tlv(0x06, b"\x2a\x86\x48\x86\xf7\x0d\x01\x07\x02")
    oid_data = _der_tlv(0x06, b"\x2a\x86\x48\x86\xf7\x0d\x01\x07\x01")
    econtent = _der_tlv(0xA0, _der_tlv(0x04, pdf_bytes))
    encap = _der_tlv(0x30, oid_data + econtent)
    signed_data = _der_tlv(0x30, _der_tlv(0x02, b"\x01") + _der_tlv(0x31, b"") + encap)
    return _der_tlv(0x30, oid_signed_data + _der_tlv(0xA0, signed_data))


def _wrap_cms_chunked_ber(pdf_bytes: bytes, *, chunk_size: int = 1024) -> bytes:
    """Wrap PDF bytes in an indefinite-length chunked BER CMS SignedData envelope."""
    oid_signed_data = _der_tlv(0x06, b"\x2a\x86\x48\x86\xf7\x0d\x01\x07\x02")
    oid_data = _der_tlv(0x06, b"\x2a\x86\x48\x86\xf7\x0d\x01\x07\x01")
    chunks = b"".join(
        _der_tlv(0x04, pdf_bytes[idx : idx + chunk_size])
        for idx in range(0, len(pdf_bytes), chunk_size)
    )
    econtent = _ber_indef(0xA0, _ber_indef(0x24, chunks))
    encap = _ber_indef(0x30, oid_data + econtent)
    signed_data = _ber_indef(0x30, _der_tlv(0x02, b"\x01") + _der_tlv(0x31, b"") + encap)
    return _ber_indef(0x30, oid_signed_data + _ber_indef(0xA0, signed_data))


def test_is_pdf_bytes_accepts_plain_and_cms_signed() -> None:
    """Accept both plain %PDF- headers and CMS/PKCS#7 signed PDF envelopes."""
    assert is_pdf_bytes(b"%PDF-1.7\n")
    assert is_pdf_bytes(b"\x30\x83\x03\x01\x0f\x06\t*" + b"\x00" * 64 + b"%PDF-1.7\n")
    assert not is_pdf_bytes(b"PK\x03\x04")
    assert not is_pdf_bytes(b"")


def test_parse_real_multipage_pdf_plain_der_and_chunked_ber(tmp_path: Path) -> None:
    """Parse a real multi-page PyMuPDF PDF directly and inside DER and chunked-BER CMS."""
    pdf_bytes = _build_multipage_pdf()
    der_cms = _wrap_cms_der(pdf_bytes)
    ber_cms = _wrap_cms_chunked_ber(pdf_bytes)

    assert extract_cms_pdf_bytes(der_cms) == pdf_bytes
    assert extract_cms_pdf_bytes(ber_cms) == pdf_bytes

    for label, payload in (("plain", pdf_bytes), ("der", der_cms), ("ber", ber_cms)):
        pdf_path = tmp_path / f"{label}.pdf"
        pdf_path.write_bytes(payload)

        statement = parse_statement(pdf_path)
        txns = parse_pdf(pdf_path)

        assert len(txns) == 2
        assert statement.is_balanced()
        assert statement.summary is not None
        assert statement.summary.account_iban == SYNTHETIC_IBAN
        assert statement.summary.generated_at == date(2026, 12, 15)
        assert statement.summary.total_expenses == 9200
        assert statement.summary.total_income == 50000
        assert statement.transactions[0].details == "DEMO MULTILINE SHOP"
        assert statement.transactions[0].balance == 140800
        assert statement.transactions[1].details == "DEMO INCOME"
        assert statement.transactions[1].balance == 150000


def test_parse_pdf_rejects_malformed_date_row() -> None:
    """Raise ValueError when a date-like PDF table row has an invalid amount."""
    bad_row = list(_PAGE1_ROW)
    bad_row[3] = "-92,00"
    pdf_bytes = _build_multipage_pdf(page1_rows=[bad_row])

    with pytest.raises(ValueError, match="Failed to parse PDF transaction row"):
        parse_statement_pdf_bytes(pdf_bytes)


def test_parse_pdf_rejects_conflicting_page_currencies() -> None:
    """Reject PDF statements whose repeated table headers change card currency."""
    eur_header = list(_TABLE_HEADER)
    eur_header[3] = "Сума в валюті<br>картки (EUR)"
    pdf_bytes = _build_multipage_pdf(page2_header=eur_header)

    with pytest.raises(ValueError, match="Conflicting card currencies"):
        parse_statement_pdf_bytes(pdf_bytes)


def test_parse_pdf_enforces_page_limit() -> None:
    """Reject PDF documents that exceed MAX_PDF_PAGES."""
    doc = pymupdf.open()
    for _ in range(MAX_PDF_PAGES + 1):
        doc.new_page(width=200, height=200)
    raw = bytes(doc.tobytes())
    doc.close()

    with pytest.raises(ValueError, match="page limit"):
        parse_statement_pdf_bytes(raw)


def test_parse_pdf_rejects_non_pdf_bytes_and_broken_cms() -> None:
    """Reject non-PDF bytes and malformed CMS envelopes."""
    with pytest.raises(ValueError, match="not a valid PDF"):
        parse_statement_pdf_bytes(b"not a pdf")

    with pytest.raises(ValueError, match=r"ASN\.1|CMS"):
        parse_statement_pdf_bytes(b"\x30\x83\x01\x02" + b"\x00" * 20 + b"%PDF-1.7\n")
