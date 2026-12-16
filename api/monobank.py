"""Validate and serialize parsed Monobank statements for the API."""

import logging
import warnings
from hashlib import sha256

import pymupdf

from api.errors import StatementError
from monobank_parser import (
    Statement,
    Transaction,
    parse_statement_csv_text,
    parse_statement_pdf_bytes,
    parse_statement_xls_bytes,
)

# Parser diagnostics can contain private data from the upload.
logging.getLogger("monobank_parser").setLevel(logging.CRITICAL + 1)
pymupdf.TOOLS.mupdf_display_errors(on=False)
pymupdf.TOOLS.mupdf_display_warnings(on=False)


def _parse_upload(body: bytearray, file_format: str) -> Statement:
    """Parse raw Monobank upload bytes without exposing parser exception details."""
    raw = bytes(body)
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            if file_format == "pdf":
                return parse_statement_pdf_bytes(raw)
            if file_format in {"xls", "xlsx"}:
                return parse_statement_xls_bytes(raw)
            if file_format == "csv":
                return parse_statement_csv_text(raw.decode("utf-8-sig"))
    except (
        ArithmeticError,
        KeyError,
        UnicodeDecodeError,
        ValueError,
        TypeError,
        OSError,
        RuntimeError,
    ):
        raise StatementError(code="parse_error", detail="Unable to parse the statement.") from None
    except Exception:  # noqa: BLE001 - Parser exceptions can contain private statement data.
        message = "Unexpected statement parser failure."
        raise RuntimeError(message) from None
    raise StatementError(code="unsupported_format")


def _base_external_id(tx: Transaction) -> str:
    """Build a deterministic non-null base external_id for a Monobank transaction."""
    ts = int(tx.operation_at.timestamp())
    if tx.balance is not None:
        return f"mono:{ts}:{tx.amount}:{tx.balance}"
    fingerprint = "|".join(
        [
            str(ts),
            str(tx.amount),
            tx.details,
            "" if tx.mcc is None else str(tx.mcc),
            "" if tx.original_amount is None else str(tx.original_amount),
            tx.original_currency or "",
        ]
    )
    digest = sha256(fingerprint.encode("utf-8")).hexdigest()[:16]
    return f"mono:{ts}:{tx.amount}:h{digest}"


def parse_monobank(body: bytearray, file_format: str) -> dict[str, object]:
    """Parse the uploaded Monobank statement and return its API fields."""
    content_sha256 = sha256(body).hexdigest()
    statement = _parse_upload(body, file_format)
    summary = statement.summary
    if summary is None:
        raise StatementError(code="missing_summary")
    if not statement.is_balanced():
        raise StatementError(code="unbalanced_statement")

    transactions = []
    skipped_zero_amount = 0
    id_counts: dict[str, int] = {}
    for tx in statement.transactions:
        if tx.amount == 0:
            skipped_zero_amount += 1
            continue

        base_id = _base_external_id(tx)
        occurrence = id_counts.get(base_id, 0) + 1
        id_counts[base_id] = occurrence
        external_id = base_id if occurrence == 1 else f"{base_id}:{occurrence}"

        original_currency = tx.original_currency
        original_amount = None
        if not original_currency or original_currency == summary.currency:
            original_currency = None
        elif tx.original_amount is not None:
            original_amount = abs(tx.original_amount) * (-1 if tx.amount < 0 else 1)

        transactions.append(
            {
                "external_id": external_id,
                "transaction_date": tx.date.isoformat(),
                "booked_at": tx.operation_at.isoformat(),
                "amount_minor": tx.amount,
                "original_amount_minor": original_amount,
                "original_currency": original_currency,
                "description": tx.details if tx.details.strip() else "Monobank",
                "payee": None,
            }
        )

    account_iban = (
        "".join(summary.account_iban.split()).upper() if summary.account_iban is not None else None
    )
    return {
        "content_sha256": content_sha256,
        "skipped_zero_amount": skipped_zero_amount,
        "summary": {
            "account_iban": account_iban,
            "currency": summary.currency,
            "period_start": summary.period_start.isoformat(),
            "period_end": summary.period_end.isoformat(),
            "opening_balance": summary.opening_balance,
            "closing_balance": summary.closing_balance,
        },
        "transactions": transactions,
    }
