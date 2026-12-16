"""Validate and serialize parsed Kredobank statements for the unified API."""

import logging
import warnings
from hashlib import sha256
from tempfile import NamedTemporaryFile

import pymupdf
from kredobank_parser import Statement, parse_statement

from api.errors import StatementError

# Parser diagnostics can contain document numbers or data from the upload.
logging.getLogger("kredobank_parser").setLevel(logging.CRITICAL + 1)
pymupdf.TOOLS.mupdf_display_errors(on=False)
pymupdf.TOOLS.mupdf_display_warnings(on=False)


def _parse_upload(body: bytearray, file_format: str) -> Statement:
    """Parse a temporary file without exposing parser exception details."""
    with NamedTemporaryFile(suffix=f".{file_format}", delete_on_close=False) as upload:
        upload.write(body)
        upload.flush()
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                statement = parse_statement(upload.name, mode="details")
        except (ArithmeticError, KeyError, ValueError, TypeError, OSError, RuntimeError):
            raise StatementError(
                code="parse_error", detail="Unable to parse the statement."
            ) from None
        except Exception:  # noqa: BLE001 - Parser exceptions can contain private statement data.
            message = "Unexpected statement parser failure."
            raise RuntimeError(message) from None
    return statement


def parse_kredobank(body: bytearray, file_format: str) -> dict[str, object]:
    """Parse the uploaded Kredobank statement and return its API fields."""
    content_sha256 = sha256(body).hexdigest()
    statement = _parse_upload(body, file_format)
    summary = statement.summary
    if summary is None:
        raise StatementError(code="missing_summary")
    if not statement.is_balanced():
        raise StatementError(code="unbalanced_statement")

    transactions = []
    external_ids: set[str] = set()
    for tx in statement.transactions:
        if tx.amount == 0:
            raise StatementError(code="zero_amount_transaction")

        external_id = None
        if tx.doc_number and tx.posted_date is not None:
            external_id = f"{tx.posted_date.isoformat()}:{tx.doc_number}"
            if external_id in external_ids:
                raise StatementError(code="duplicate_external_id")
            external_ids.add(external_id)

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
                "booked_at": tx.operation_at.isoformat() if tx.operation_at else None,
                "amount_minor": tx.amount,
                "original_amount_minor": original_amount,
                "original_currency": original_currency,
                "description": tx.details if tx.details.strip() else "Kredobank",
                "payee": tx.merchant or None,
            }
        )

    return {
        "content_sha256": content_sha256,
        "summary": {
            "account_iban": "".join(summary.account_iban.split()).upper(),
            "currency": summary.currency,
            "period_start": summary.period_start.isoformat(),
            "period_end": summary.period_end.isoformat(),
            "opening_balance": summary.opening_balance,
            "closing_balance": summary.closing_balance,
        },
        "transactions": transactions,
    }
