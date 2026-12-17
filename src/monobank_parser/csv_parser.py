"""Parse Monobank CSV account statements."""

import csv
import datetime as dt
import itertools
from io import StringIO
from pathlib import Path

from monobank_parser._common import (
    MAX_TRANSACTIONS,
    build_transaction,
    extract_header_currency,
    is_table_header_row,
    resolve_dst_folds,
    resolve_statement_currency,
)
from monobank_parser.models import (
    Currency,
    Statement,
    StatementSummary,
    Transaction,
    _consecutive_balances_match,
    _reorder_tied_balances,
    is_oldest_first,
)

__all__ = ["parse_csv", "parse_statement_csv", "parse_statement_csv_text"]


def _build_csv_summary(
    transactions: tuple[Transaction, ...], currency: Currency
) -> StatementSummary | None:
    """Derive a period and balance summary from parsed CSV transactions."""
    if not transactions:
        return None
    period_start = min(tx.date for tx in transactions)
    period_end = max(tx.date for tx in transactions)
    ordered = transactions if is_oldest_first(transactions) else tuple(reversed(transactions))
    repaired = _reconciled_csv_order(ordered)
    if repaired is not None:
        ordered = repaired
    oldest, newest = ordered[0], ordered[-1]
    closing_balance = newest.balance
    opening_balance = oldest.balance - oldest.amount if oldest.balance is not None else None
    return StatementSummary(
        account_iban=None,
        currency=currency,
        period_start=period_start,
        period_end=period_end,
        opening_balance=opening_balance,
        closing_balance=closing_balance,
    )


def _reconciled_csv_order(transactions: tuple[Transaction, ...]) -> tuple[Transaction, ...] | None:
    if len(transactions) <= 1 or any(tx.balance is None for tx in transactions):
        return None
    timestamps = [tx.operation_at.astimezone(dt.UTC) for tx in transactions]
    if any(left > right for left, right in itertools.pairwise(timestamps)):
        return None
    groups = [
        list(group)
        for _, group in itertools.groupby(
            transactions, key=lambda tx: tx.operation_at.astimezone(dt.UTC)
        )
    ]
    if all(len(group) == 1 for group in (groups[0], groups[-1])):
        return None
    if any(
        len(group) > 1 and sum(tx.amount for tx in group) == 0 for group in (groups[0], groups[-1])
    ):
        return None
    ordered = _reorder_tied_balances(transactions, None)
    if ordered is None or not _consecutive_balances_match(ordered, range(len(ordered))):
        return None
    return ordered


def parse_statement_csv_text(text: str, *, currency: Currency | None = None) -> Statement:
    """Parse Monobank CSV statement text into a structured Statement."""
    reader = csv.reader(StringIO(text.lstrip("\ufeff")))
    header_row: list[str] | None = None
    header_row_num = 0
    for idx, row in enumerate(reader, start=1):
        if any(cell.strip() for cell in row):
            header_row = row
            header_row_num = idx
            break

    if header_row is None:
        return Statement(transactions=(), summary=None)
    if not is_table_header_row(header_row):
        msg = "CSV file does not start with a Monobank statement header."
        raise ValueError(msg)

    detected_currency = extract_header_currency(header_row)
    resolved_currency: Currency = resolve_statement_currency(currency, detected_currency)

    transactions: list[Transaction] = []
    for current_row_num, row in enumerate(reader, start=header_row_num + 1):
        if not any(cell.strip() for cell in row):
            continue
        try:
            tx = build_transaction(row, currency=resolved_currency)
        except (TypeError, ValueError) as exc:
            msg = f"Failed to parse CSV row {current_row_num}."
            raise ValueError(msg) from exc
        if tx is None:
            msg = f"Failed to parse CSV row {current_row_num}."
            raise ValueError(msg)
        transactions.append(tx)
        if len(transactions) > MAX_TRANSACTIONS:
            msg = f"CSV statement exceeds the {MAX_TRANSACTIONS} transaction limit."
            raise ValueError(msg)

    tx_tuple = resolve_dst_folds(transactions)
    summary = _build_csv_summary(tx_tuple, resolved_currency)
    return Statement(transactions=tx_tuple, summary=summary)


def parse_statement_csv(path: Path | str, *, currency: Currency | None = None) -> Statement:
    """Parse a Monobank CSV statement file into a structured Statement."""
    resolved = Path(path).resolve()
    if not resolved.exists():
        msg = f"Statement file not found: {resolved}"
        raise FileNotFoundError(msg)
    if resolved.is_dir():
        msg = f"Expected a CSV file, got a directory: {resolved}"
        raise IsADirectoryError(msg)
    return parse_statement_csv_text(
        resolved.read_text(encoding="utf-8-sig"),
        currency=currency,
    )


def parse_csv(path: Path | str, *, currency: Currency | None = None) -> list[Transaction]:
    """Parse a Monobank CSV statement file and return its transactions."""
    return list(parse_statement_csv(path, currency=currency).transactions)
