"""Parse Monobank XLS and XLSX account statements."""

import dataclasses
import warnings
from io import BytesIO
from pathlib import Path
from zipfile import BadZipFile, ZipFile

from openpyxl import load_workbook

from monobank_parser._common import (
    MAX_TRANSACTIONS,
    build_transaction,
    extract_header_currency,
    is_table_header_row,
    is_transaction_candidate,
    normalize_text,
    parse_header_summary,
    resolve_dst_folds,
    resolve_statement_currency,
)
from monobank_parser.models import Currency, Statement, StatementSummary, Transaction

__all__ = [
    "MAX_UNCOMPRESSED_XLS_BYTES",
    "parse_statement_xls",
    "parse_statement_xls_bytes",
    "parse_xls",
]

_OLE2_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
_ZIP_MAGIC = b"PK"
MAX_UNCOMPRESSED_XLS_BYTES = 100 * 1024 * 1024


def _validate_ooxml_zip(raw: bytes) -> None:
    """Validate OOXML magic bytes and bound total uncompressed archive size."""
    if raw.startswith(_OLE2_MAGIC):
        msg = "Legacy binary .xls format is unsupported; export OOXML .xls/.xlsx or use PDF/CSV."
        raise ValueError(msg)
    if not raw.startswith(_ZIP_MAGIC):
        msg = "Statement file is not a valid OOXML workbook."
        raise ValueError(msg)

    try:
        with ZipFile(BytesIO(raw)) as archive:
            total_uncompressed = 0
            for info in archive.infolist():
                total_uncompressed += info.file_size
                if total_uncompressed > MAX_UNCOMPRESSED_XLS_BYTES:
                    msg = "Workbook uncompressed size exceeds the 100 MiB limit."
                    raise ValueError(msg)
    except (BadZipFile, OSError) as exc:
        msg = "Unable to open workbook archive."
        raise ValueError(msg) from exc


def _parse_xls_row(
    row: tuple[object, ...], *, row_idx: int, currency: Currency
) -> Transaction | None:
    """Parse one workbook row after the header and reject malformed transaction rows."""
    if not any(cell is not None and str(cell).strip() for cell in row):
        return None
    if is_table_header_row(row):
        return None
    if not is_transaction_candidate(row):
        return None
    try:
        tx = build_transaction(row, currency=currency)
    except (TypeError, ValueError) as exc:
        msg = f"Failed to parse workbook transaction row {row_idx}."
        raise ValueError(msg) from exc
    if tx is None:
        msg = f"Failed to parse workbook transaction row {row_idx}."
        raise ValueError(msg)
    return tx


def _resolve_header_and_currency(
    header_lines: list[str],
    header_row: tuple[object, ...],
    *,
    currency: Currency | None,
) -> tuple[StatementSummary | None, Currency]:
    """Parse statement header metadata and resolve the card currency."""
    table_currency = extract_header_currency(header_row)
    summary, header_currency = parse_header_summary(header_lines, fallback_currency=table_currency)
    resolved_currency = resolve_statement_currency(currency, header_currency, table_currency)
    if summary is not None and summary.currency != resolved_currency:
        summary = dataclasses.replace(summary, currency=resolved_currency)
    return summary, resolved_currency


def parse_statement_xls_bytes(raw: bytes, *, currency: Currency | None = None) -> Statement:
    """Parse Monobank XLS/XLSX statement bytes into a structured Statement."""
    _validate_ooxml_zip(raw)

    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            workbook = load_workbook(BytesIO(raw), read_only=True, data_only=True)
    except (BadZipFile, OSError, KeyError, ValueError) as exc:
        msg = "Unable to open workbook."
        raise ValueError(msg) from exc

    header_lines: list[str] = []
    resolved_currency: Currency = currency or "UAH"
    summary = None
    seen_header = False
    transactions: list[Transaction] = []

    try:
        if not workbook.worksheets:
            msg = "Workbook does not contain any worksheets."
            raise ValueError(msg)
        sheet = workbook.worksheets[0]
        for row_idx, row in enumerate(sheet.iter_rows(values_only=True), start=1):
            if not seen_header:
                if is_table_header_row(row):
                    seen_header = True
                    summary, resolved_currency = _resolve_header_and_currency(
                        header_lines, row, currency=currency
                    )
                    continue
                joined = " ".join(part for cell in row if (part := normalize_text(cell)))
                if joined:
                    header_lines.append(joined)
                continue

            tx = _parse_xls_row(row, row_idx=row_idx, currency=resolved_currency)
            if tx is None:
                continue
            transactions.append(tx)
            if len(transactions) > MAX_TRANSACTIONS:
                msg = f"Workbook statement exceeds the {MAX_TRANSACTIONS} transaction limit."
                raise ValueError(msg)
    finally:
        workbook.close()

    if not seen_header:
        msg = "Workbook does not contain a Monobank transaction table header."
        raise ValueError(msg)

    return Statement(transactions=resolve_dst_folds(transactions), summary=summary)


def parse_statement_xls(path: Path | str, *, currency: Currency | None = None) -> Statement:
    """Parse a Monobank XLS or XLSX statement file into a structured Statement."""
    resolved = Path(path).resolve()
    if not resolved.exists():
        msg = f"Statement file not found: {resolved}"
        raise FileNotFoundError(msg)
    if resolved.is_dir():
        msg = f"Expected an XLS or XLSX file, got a directory: {resolved}"
        raise IsADirectoryError(msg)
    return parse_statement_xls_bytes(resolved.read_bytes(), currency=currency)


def parse_xls(path: Path | str, *, currency: Currency | None = None) -> list[Transaction]:
    """Parse a Monobank XLS or XLSX statement file and return its transactions."""
    return list(parse_statement_xls(path, currency=currency).transactions)
