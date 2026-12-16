"""Command-line interface for parsing Monobank PDF, XLS, and CSV statements."""

import argparse
import csv
import json
import sys
from collections.abc import Sequence
from io import StringIO
from pathlib import Path
from typing import cast

from monobank_parser.models import Currency, OutputFormat, Statement, Transaction
from monobank_parser.parser import parse_statement

_INPUT_SUFFIXES = {".pdf", ".xls", ".xlsx", ".csv"}

_CSV_FIELDS = (
    "date",
    "operation_at",
    "details",
    "mcc",
    "amount",
    "currency",
    "original_amount",
    "original_currency",
    "exchange_rate",
    "commission",
    "cashback",
    "balance",
)


def collect_input_paths(path: Path) -> list[Path]:
    """Return supported statement file paths in sorted filename order."""
    resolved = path.resolve()
    if not resolved.exists():
        msg = f"Path not found: {resolved}"
        raise FileNotFoundError(msg)
    if resolved.is_file():
        suffix = resolved.suffix.lower()
        if suffix not in _INPUT_SUFFIXES:
            msg = f"Expected a .pdf, .xls, .xlsx, or .csv file: {resolved}"
            raise ValueError(msg)
        return [resolved]
    if resolved.is_dir():
        return [
            item
            for item in sorted(resolved.iterdir())
            if item.is_file() and item.suffix.lower() in _INPUT_SUFFIXES
        ]
    msg = f"Unsupported input path: {resolved}"
    raise ValueError(msg)


def format_transactions(
    transactions: Sequence[Transaction],
    output_format: OutputFormat,
) -> str:
    """Format parsed transactions as JSON or CSV text."""
    if output_format == "json":
        return json.dumps(
            [txn.to_dict() for txn in transactions],
            ensure_ascii=False,
            indent=2,
        )
    if not transactions:
        return ""
    buffer = StringIO()
    writer = csv.DictWriter(buffer, fieldnames=_CSV_FIELDS, lineterminator="\n")
    writer.writeheader()
    for txn in transactions:
        writer.writerow(txn.to_dict())
    return buffer.getvalue()


def build_parser() -> argparse.ArgumentParser:
    """Build the CLI argument parser."""
    parser = argparse.ArgumentParser(
        prog="monobank-parser",
        description="Parse Monobank PDF, XLS, XLSX, and CSV account statements into JSON or CSV.",
    )
    parser.add_argument(
        "input",
        type=Path,
        help="Path to a statement file or a directory of statement files.",
    )
    parser.add_argument(
        "-f",
        "--format",
        dest="output_format",
        choices=("json", "csv"),
        default="json",
        help="Output format (default: json).",
    )
    parser.add_argument(
        "-c",
        "--currency",
        type=str.upper,
        choices=("UAH", "USD", "EUR", "PLN"),
        default=None,
        help=(
            "Override the statement currency (default: auto-detected from header, "
            "fallback UAH). The override must match a currency the statement declares. "
            "A conflicting override is an error."
        ),
    )
    parser.add_argument(
        "-o",
        "--output",
        type=Path,
        default=None,
        help="Write output to file path instead of stdout.",
    )
    parser.add_argument(
        "--verify",
        action="store_true",
        help=(
            "Verify parsed totals against statement balances and fail on mismatch. "
            "A statement without balance evidence fails verification."
        ),
    )
    return parser


def _write_output(rendered: str, output_path: Path | None) -> None:
    """Write output to a file or stdout with a final newline if it is not empty."""
    content = rendered if (not rendered or rendered.endswith("\n")) else f"{rendered}\n"
    if output_path is not None:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(content, encoding="utf-8")
        return
    sys.stdout.write(content)


def _load_statement(input_path: Path, *, currency: Currency | None) -> Statement | None:
    """Parse a statement or report the error to stderr."""
    try:
        return parse_statement(input_path, currency=currency)
    except (OSError, RuntimeError, ValueError) as exc:
        sys.stderr.write(f"error: failed to parse {input_path.name}: {exc}\n")
        return None


def main(argv: Sequence[str] | None = None) -> int:
    """Run the Monobank statement parser CLI and return an exit status code."""
    args = build_parser().parse_args(argv)
    input_path: Path = args.input
    output_format = cast("OutputFormat", args.output_format)
    currency = cast("Currency | None", args.currency)
    output_path: Path | None = args.output
    verify: bool = bool(args.verify)

    try:
        input_paths = collect_input_paths(input_path)
    except (FileNotFoundError, ValueError) as exc:
        sys.stderr.write(f"error: {exc}\n")
        return 1

    if not input_paths:
        sys.stderr.write(f"warning: no statement files found in {input_path}\n")
        _write_output(format_transactions((), output_format), output_path)
        return 0

    all_transactions: list[Transaction] = []
    for statement_path in input_paths:
        statement = _load_statement(statement_path, currency=currency)
        if statement is None:
            return 1
        if verify and statement.summary is None:
            sys.stderr.write(
                f"error: balance verification failed for {statement_path.name}: missing summary\n"
            )
            return 1
        if verify and not statement.is_balanced():
            sys.stderr.write(
                f"error: balance verification failed for {statement_path.name} "
                f"(income={statement.computed_income}, expenses={statement.computed_expenses})\n"
            )
            return 1
        all_transactions.extend(statement.transactions)

    _write_output(format_transactions(all_transactions, output_format), output_path)
    return 0
