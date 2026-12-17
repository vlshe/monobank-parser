"""Parse Monobank PDF account statements, including CMS-signed PDFs."""

import inspect
from dataclasses import replace
from pathlib import Path

import pymupdf

from monobank_parser._common import (
    EXPECTED_COLUMNS,
    MAX_TRANSACTIONS,
    build_transaction,
    extract_header_currency,
    is_table_header_row,
    is_transaction_candidate,
    parse_header_summary,
    resolve_dst_folds,
    resolve_statement_currency,
)
from monobank_parser.models import Currency, Statement, Transaction

__all__ = [
    "MAX_PDF_PAGES",
    "extract_cms_pdf_bytes",
    "is_pdf_bytes",
    "parse_pdf",
    "parse_statement_pdf",
    "parse_statement_pdf_bytes",
]

_PDF_MAGIC = b"%PDF-"
_CMS_PREFIX = b"\x30"
_OID_SIGNED_DATA = b"\x2a\x86\x48\x86\xf7\x0d\x01\x07\x02"
_TAG_INTEGER = 0x02
_TAG_OCTET_STRING = 0x04
_TAG_OID = 0x06
_TAG_CONSTRUCTED_OCTET_STRING = 0x24
_TAG_SEQUENCE = 0x30
_TAG_SET = 0x31
_TAG_CONTEXT_0 = 0xA0
_MAX_BER_DEPTH = 32
MAX_PDF_PAGES = 200


def _supports_use_layout() -> bool:
    """Return whether the installed PyMuPDF Page.find_tables accepts use_layout."""
    table_module = getattr(pymupdf, "table", None)
    find_tables = getattr(table_module, "find_tables", None)
    if not callable(find_tables):
        return False
    try:
        return "use_layout" in inspect.signature(find_tables).parameters
    except (TypeError, ValueError):
        return False


_FIND_TABLES_SUPPORTS_USE_LAYOUT = _supports_use_layout()


def is_pdf_bytes(raw: bytes | bytearray) -> bool:
    """Return whether bytes represent a plain PDF or a CMS-signed PDF."""
    if raw.startswith(_PDF_MAGIC):
        return True
    if not raw.startswith(_CMS_PREFIX):
        return False
    try:
        extract_cms_pdf_bytes(bytes(raw))
    except ValueError:
        return False
    return True


def _read_tlv_header(data: bytes, offset: int, end: int) -> tuple[int, int, int | None]:
    """Read an ASN.1 BER/DER tag and length.

    Return (tag, value_start, value_end_or_None_for_indefinite).
    """
    if offset + 2 > end:
        msg = "Truncated ASN.1 TLV header."
        raise ValueError(msg)
    tag = data[offset]
    length_byte = data[offset + 1]
    pos = offset + 2
    if length_byte == 0x80:  # noqa: PLR2004
        if not (tag & 0x20):
            msg = "Indefinite length is invalid for primitive ASN.1 tags."
            raise ValueError(msg)
        return (tag, pos, None)
    if length_byte < 0x80:  # noqa: PLR2004
        val_end = pos + length_byte
        if val_end > end:
            msg = "ASN.1 element exceeds buffer bounds."
            raise ValueError(msg)
        return (tag, pos, val_end)
    num_bytes = length_byte & 0x7F
    if num_bytes == 0 or pos + num_bytes > end:
        msg = "Invalid ASN.1 long-form length."
        raise ValueError(msg)
    length = int.from_bytes(data[pos : pos + num_bytes], "big")
    pos += num_bytes
    val_end = pos + length
    if val_end > end:
        msg = "ASN.1 element exceeds buffer bounds."
        raise ValueError(msg)
    return (tag, pos, val_end)


def _skip_tlv(data: bytes, offset: int, end: int, *, depth: int = 0) -> int:
    """Skip one DER or indefinite-length BER TLV element and return the next offset."""
    if depth > _MAX_BER_DEPTH:
        msg = "ASN.1 nesting depth exceeded."
        raise ValueError(msg)
    _tag, pos, val_end = _read_tlv_header(data, offset, end)
    if val_end is not None:
        return val_end
    while pos + 2 <= end:
        if data[pos] == 0 and data[pos + 1] == 0:
            return pos + 2
        pos = _skip_tlv(data, pos, end, depth=depth + 1)
    msg = "Missing BER end-of-contents marker."
    raise ValueError(msg)


def _read_octet_string(data: bytes, offset: int, end: int, *, depth: int = 0) -> tuple[bytes, int]:
    """Read a primitive DER or constructed BER OCTET STRING."""
    if depth > _MAX_BER_DEPTH:
        msg = "ASN.1 octet string nesting depth exceeded."
        raise ValueError(msg)
    tag, pos, val_end = _read_tlv_header(data, offset, end)
    if tag == _TAG_OCTET_STRING:
        if val_end is None:
            msg = "Primitive OCTET STRING cannot use indefinite length."
            raise ValueError(msg)
        return (data[pos:val_end], val_end)
    if tag != _TAG_CONSTRUCTED_OCTET_STRING:
        msg = "Expected ASN.1 OCTET STRING in CMS eContent."
        raise ValueError(msg)

    chunks = bytearray()
    if val_end is None:
        while pos + 2 <= end:
            if data[pos] == 0 and data[pos + 1] == 0:
                return (bytes(chunks), pos + 2)
            chunk, pos = _read_octet_string(data, pos, end, depth=depth + 1)
            chunks.extend(chunk)
        msg = "Missing BER end-of-contents marker in OCTET STRING."
        raise ValueError(msg)

    while pos < val_end:
        chunk, pos = _read_octet_string(data, pos, val_end, depth=depth + 1)
        chunks.extend(chunk)
    return (bytes(chunks), val_end)


def _enter_container(
    data: bytes, offset: int, limit: int, expected_tag: int, error_msg: str
) -> tuple[int, int]:
    """Read an ASN.1 container header and return its inner (start, end) bounds."""
    tag, pos, val_end = _read_tlv_header(data, offset, limit)
    if tag != expected_tag:
        raise ValueError(error_msg)
    return (pos, val_end if val_end is not None else limit)


def extract_cms_pdf_bytes(raw: bytes) -> bytes:
    """Extract embedded PDF bytes from a DER or BER CMS SignedData envelope.

    This function extracts eContent octets only. It does not verify signer
    authenticity, certificate chains, or cryptographic signatures.
    """
    pos, ci_end = _enter_container(
        raw, 0, len(raw), _TAG_SEQUENCE, "CMS envelope must start with an ASN.1 SEQUENCE."
    )
    oid_tag, oid_start, oid_end = _read_tlv_header(raw, pos, ci_end)
    if oid_tag != _TAG_OID or oid_end is None or raw[oid_start:oid_end] != _OID_SIGNED_DATA:
        msg = "CMS envelope is not a SignedData ContentInfo."
        raise ValueError(msg)

    sd_offset, sd_limit = _enter_container(
        raw, oid_end, ci_end, _TAG_CONTEXT_0, "CMS SignedData content wrapper is missing."
    )
    pos, sd_inner_end = _enter_container(
        raw, sd_offset, sd_limit, _TAG_SEQUENCE, "CMS SignedData must be an ASN.1 SEQUENCE."
    )

    ver_tag, _ver_start, ver_end = _read_tlv_header(raw, pos, sd_inner_end)
    if ver_tag != _TAG_INTEGER or ver_end is None:
        msg = "CMS SignedData version is invalid."
        raise ValueError(msg)

    _enter_container(
        raw, ver_end, sd_inner_end, _TAG_SET, "CMS SignedData digestAlgorithms SET is missing."
    )
    eci_offset = _skip_tlv(raw, ver_end, sd_inner_end)
    pos, eci_inner_end = _enter_container(
        raw, eci_offset, sd_inner_end, _TAG_SEQUENCE, "CMS encapContentInfo must be a SEQUENCE."
    )

    etype_tag, _etype_start, etype_end = _read_tlv_header(raw, pos, eci_inner_end)
    if etype_tag != _TAG_OID or etype_end is None:
        msg = "CMS eContentType OID is missing."
        raise ValueError(msg)

    ec_offset, ec_limit = _enter_container(
        raw, etype_end, eci_inner_end, _TAG_CONTEXT_0, "CMS eContent wrapper is missing."
    )
    payload, _next_pos = _read_octet_string(raw, ec_offset, ec_limit)
    if not payload.startswith(_PDF_MAGIC):
        msg = "CMS eContent does not contain a PDF document."
        raise ValueError(msg)
    return payload


def _unwrap_pdf_bytes(raw: bytes) -> bytes:
    """Return raw PDF bytes from a plain PDF or CMS SignedData envelope."""
    if raw.startswith(_PDF_MAGIC):
        return raw
    if raw.startswith(_CMS_PREFIX):
        return extract_cms_pdf_bytes(raw)
    msg = "Statement file is not a valid PDF document."
    raise ValueError(msg)


def _extract_pdf_payload(raw: bytes) -> tuple[list[str], list[list[object]]]:
    """Open PDF bytes with PyMuPDF and return page-1 header lines and table rows."""
    pdf_bytes = _unwrap_pdf_bytes(raw)

    try:
        doc = pymupdf.open(stream=pdf_bytes, filetype="pdf")
    except Exception as exc:
        msg = "Unable to open PDF document."
        raise ValueError(msg) from exc

    header_lines: list[str] = []
    table_rows: list[list[object]] = []
    with doc:
        page_count = len(doc)
        if page_count == 0:
            msg = "PDF document has no pages."
            raise ValueError(msg)
        if page_count > MAX_PDF_PAGES:
            msg = f"PDF document exceeds the {MAX_PDF_PAGES} page limit."
            raise ValueError(msg)
        first_page_text = doc[0].get_text("text")
        if isinstance(first_page_text, str):
            header_lines = first_page_text.splitlines()
        for page_idx in range(page_count):
            page = doc[page_idx]
            finder = (
                page.find_tables(use_layout=False)
                if _FIND_TABLES_SUPPORTS_USE_LAYOUT
                else page.find_tables()
            )
            for table in finder.tables:
                extracted = table.extract()
                if not extracted or max(len(row) for row in extracted) < EXPECTED_COLUMNS:
                    continue
                table_rows.extend(list(row) for row in extracted)
                if len(table_rows) > MAX_TRANSACTIONS + MAX_PDF_PAGES:
                    msg = f"PDF statement exceeds the {MAX_TRANSACTIONS} transaction limit."
                    raise ValueError(msg)

    return (header_lines, table_rows)


def _detect_table_currency(table_rows: list[list[object]]) -> tuple[bool, Currency | None]:
    """Detect the table header and verify consistent card currency across pages."""
    table_currency: Currency | None = None
    seen_header = False
    for row in table_rows:
        if not is_table_header_row(row):
            continue
        seen_header = True
        row_currency = extract_header_currency(row)
        if table_currency is None:
            table_currency = row_currency
        elif row_currency is not None and row_currency != table_currency:
            msg = "Conflicting card currencies across PDF table headers."
            raise ValueError(msg)
    return (seen_header, table_currency)


def _parse_pdf_row(row: list[object], *, row_idx: int, currency: Currency) -> Transaction | None:
    """Parse one PDF table row and reject malformed transaction candidates."""
    if not is_transaction_candidate(row):
        return None
    try:
        tx = build_transaction(row, currency=currency)
    except (TypeError, ValueError) as exc:
        msg = f"Failed to parse PDF transaction row {row_idx}."
        raise ValueError(msg) from exc
    if tx is None:
        msg = f"Failed to parse PDF transaction row {row_idx}."
        raise ValueError(msg)
    return tx


def parse_statement_pdf_bytes(raw: bytes, *, currency: Currency | None = None) -> Statement:
    """Parse Monobank PDF statement bytes into a structured Statement."""
    header_lines, table_rows = _extract_pdf_payload(raw)
    seen_header, table_currency = _detect_table_currency(table_rows)
    if not seen_header:
        msg = "PDF document does not contain a Monobank transaction table."
        raise ValueError(msg)

    summary, header_currency = parse_header_summary(header_lines, fallback_currency=table_currency)
    resolved_currency = resolve_statement_currency(currency, header_currency, table_currency)
    if summary is not None and summary.currency != resolved_currency:
        summary = replace(summary, currency=resolved_currency)

    in_table = False
    transactions: list[Transaction] = []
    for row_idx, row in enumerate(table_rows, start=1):
        if is_table_header_row(row):
            in_table = True
            continue
        if not in_table:
            continue
        tx = _parse_pdf_row(row, row_idx=row_idx, currency=resolved_currency)
        if tx is None:
            continue
        transactions.append(tx)
        if len(transactions) > MAX_TRANSACTIONS:
            msg = f"PDF statement exceeds the {MAX_TRANSACTIONS} transaction limit."
            raise ValueError(msg)

    return Statement(transactions=resolve_dst_folds(transactions), summary=summary)


def parse_statement_pdf(path: Path | str, *, currency: Currency | None = None) -> Statement:
    """Parse a Monobank PDF statement file into a structured Statement."""
    resolved = Path(path).resolve()
    if not resolved.exists():
        msg = f"Statement file not found: {resolved}"
        raise FileNotFoundError(msg)
    if resolved.is_dir():
        msg = f"Expected a PDF file, got a directory: {resolved}"
        raise IsADirectoryError(msg)
    return parse_statement_pdf_bytes(resolved.read_bytes(), currency=currency)


def parse_pdf(path: Path | str, *, currency: Currency | None = None) -> list[Transaction]:
    """Parse a Monobank PDF statement file and return its transactions."""
    return list(parse_statement_pdf(path, currency=currency).transactions)
