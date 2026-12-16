"""Dispatch Monobank statement parsing by file format."""

from pathlib import Path

from monobank_parser.csv_parser import parse_statement_csv
from monobank_parser.models import Currency, Statement, Transaction
from monobank_parser.pdf import parse_statement_pdf
from monobank_parser.xls import parse_statement_xls

__all__ = ["parse_file", "parse_statement"]


def parse_statement(path: Path | str, *, currency: Currency | None = None) -> Statement:
    """Parse a Monobank PDF, XLS, XLSX, or CSV statement based on its file suffix."""
    resolved = Path(path).resolve()
    if not resolved.exists():
        msg = f"Statement file not found: {resolved}"
        raise FileNotFoundError(msg)
    if resolved.is_dir():
        msg = f"Expected a statement file, got a directory: {resolved}"
        raise IsADirectoryError(msg)

    suffix = resolved.suffix.lower()
    if suffix == ".pdf":
        return parse_statement_pdf(resolved, currency=currency)
    if suffix in {".xls", ".xlsx"}:
        return parse_statement_xls(resolved, currency=currency)
    if suffix == ".csv":
        return parse_statement_csv(resolved, currency=currency)
    msg = f"Unsupported statement format: {resolved.suffix or resolved.name}"
    raise ValueError(msg)


def parse_file(path: Path | str, *, currency: Currency | None = None) -> list[Transaction]:
    """Return the transactions from a Monobank PDF, XLS, XLSX, or CSV statement."""
    return list(parse_statement(path, currency=currency).transactions)
