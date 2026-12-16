"""Provide constants and conversions shared by Monobank statement parsers."""

import logging
import math
import re
import unicodedata
from collections.abc import Sequence
from dataclasses import replace
from datetime import UTC, date, datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import cast
from zoneinfo import ZoneInfo

from monobank_parser.models import (
    Currency,
    StatementSummary,
    Transaction,
    balance_order_is_oldest_first,
)

__all__ = [
    "CURRENCIES",
    "EXPECTED_COLUMNS",
    "KYIV_TZ",
    "MAX_TRANSACTIONS",
    "RE_IBAN",
    "amount_to_minor",
    "build_transaction",
    "currency_exponent",
    "extract_header_currency",
    "is_date_like_cell",
    "is_table_header_row",
    "is_transaction_candidate",
    "normalize_text",
    "parse_currency",
    "parse_date",
    "parse_header_summary",
    "parse_operation_at",
    "resolve_dst_folds",
    "resolve_statement_currency",
]

logger = logging.getLogger(__name__)

KYIV_TZ = ZoneInfo("Europe/Kyiv")
CURRENCIES: frozenset[str] = frozenset({"UAH", "USD", "EUR", "PLN"})
EXPECTED_COLUMNS = 10
MAX_TRANSACTIONS = 100_000

_ZERO_DECIMAL_CURRENCIES: frozenset[str] = frozenset(
    {
        "BIF",
        "CLP",
        "DJF",
        "GNF",
        "ISK",
        "JPY",
        "KMF",
        "KRW",
        "PYG",
        "RWF",
        "UGX",
        "VND",
        "VUV",
        "XAF",
        "XOF",
        "XPF",
    }
)
_THREE_DECIMAL_CURRENCIES: frozenset[str] = frozenset(
    {"BHD", "IQD", "JOD", "KWD", "LYD", "OMR", "TND"}
)

_DASH_VALUES: frozenset[str] = frozenset({"", "-", "\u2013", "\u2014"})

RE_IBAN = re.compile(r"\b(UA\d{27})\b")
_RE_DATE = re.compile(r"(\d{2}\.\d{2}\.\d{4})")
_RE_OPERATION_AT = re.compile(r"^(\d{2}\.\d{2}\.\d{4})\s+(\d{2}:\d{2}:\d{2})$")
_RE_PERIOD = re.compile(r"(\d{2}\.\d{2}\.\d{4})\s*[-\u2013\u2014]\s*(\d{2}\.\d{2}\.\d{4})")
_RE_HEADER_AMOUNT = re.compile(r":\s*([-\u2212]?(?:\d[\d\s\u00a0]*)(?:\.\d{1,2})?)\s+([A-Z]{3})\b")
_RE_COLUMN_CURRENCY = re.compile(r"\(([A-Z]{3})\)")
_RE_ISO_CURRENCY = re.compile(r"^[A-Z]{3}$")
_RE_AMOUNT_2_GROUPED = re.compile(r"^-?\d{1,3}(?:[ \u00a0]\d{3})+(?:\.\d{1,2})?$")
_RE_AMOUNT_2_PLAIN = re.compile(r"^-?\d+(?:\.\d{1,2})?$")
_RE_AMOUNT_3_GROUPED = re.compile(r"^-?\d{1,3}(?:[ \u00a0]\d{3})+(?:\.\d{1,3})?$")
_RE_AMOUNT_3_PLAIN = re.compile(r"^-?\d+(?:\.\d{1,3})?$")
_RE_MCC_INT = re.compile(r"^\d+$")
_RE_MCC_FLOAT_INT = re.compile(r"^(\d+)\.0+$")

_SUMMARY_PREFIXES: tuple[tuple[str, str], ...] = (
    ("Баланс на початок періоду", "opening_balance"),
    ("Баланс на кінець періоду", "closing_balance"),
    ("Кредитний ліміт", "credit_limit"),
    ("Заборгованість", "debt"),
    ("Сума витрат за період", "total_expenses"),
    ("Сума зарахувань за період", "total_income"),
)


def normalize_text(value: object) -> str:
    """Normalize Unicode text and collapse internal whitespace."""
    if value is None:
        return ""
    text = unicodedata.normalize("NFC", str(value))
    return " ".join(text.split())


def currency_exponent(currency: str | None) -> int:
    """Return the ISO 4217 minor-unit exponent for a currency code."""
    if currency is None:
        return 2
    code = currency.strip().upper()
    if code in _ZERO_DECIMAL_CURRENCIES:
        return 0
    if code in _THREE_DECIMAL_CURRENCIES:
        return 3
    return 2


def parse_currency(raw: str | None) -> Currency | None:
    """Return a supported Monobank card currency code."""
    if raw is None:
        return None
    cleaned = raw.strip().upper()
    if cleaned in CURRENCIES:
        return cast("Currency", cleaned)
    return None


def extract_header_currency(header_cells: Sequence[object]) -> Currency | None:
    """Extract and validate the card currency code from the table header."""
    for cell in header_cells:
        text = normalize_text(cell)
        if "валюті картки" in text.lower():
            match = _RE_COLUMN_CURRENCY.search(text)
            if match is not None:
                code = match.group(1)
                parsed = parse_currency(code)
                if parsed is None:
                    msg = f"Unsupported card currency in table header: {code}"
                    raise ValueError(msg)
                return parsed
    return None


def is_table_header_row(cells: Sequence[object]) -> bool:
    """Return whether all 10 cells match the Monobank transaction table header."""
    if len(cells) < EXPECTED_COLUMNS:
        return False
    cols = [normalize_text(cells[idx]).lower() for idx in range(EXPECTED_COLUMNS)]
    return (
        cols[0].startswith("дата")
        and "час" in cols[0]
        and "операції" in cols[0]
        and "деталі операції" in cols[1]
        and cols[2] in {"mcc", "мсс"}
        and "сума" in cols[3]
        and "валюті картки" in cols[3]
        and "сума" in cols[4]
        and "валюті операції" in cols[4]
        and "валюта" in cols[5]
        and "курс" in cols[6]
        and "сума" in cols[7]
        and "комісій" in cols[7]
        and "сума" in cols[8]
        and "кешбек" in cols[8]
        and "залишок" in cols[9]
        and "операції" in cols[9]
    )


def is_date_like_cell(value: object) -> bool:
    """Return whether a cell contains a datetime or DD.MM.YYYY date string."""
    if isinstance(value, datetime):
        return True
    return _RE_DATE.search(normalize_text(value)) is not None


def is_transaction_candidate(cells: Sequence[object]) -> bool:
    """Return whether a row looks like a transaction: it has a date or a card amount."""
    if cells and is_date_like_cell(cells[0]):
        return True
    if len(cells) < EXPECTED_COLUMNS:
        return False
    return normalize_text(cells[3]) not in _DASH_VALUES


def resolve_statement_currency(override: Currency | None, *declared: Currency | None) -> Currency:
    """Return the statement currency, rejecting an override that conflicts with declared ones."""
    if override is not None and any(code is not None and code != override for code in declared):
        msg = "Currency override conflicts with the statement currency."
        raise ValueError(msg)
    if override is not None:
        return override
    for code in declared:
        if code is not None:
            return code
    return "UAH"


def parse_date(value: str | date | datetime) -> date | None:
    """Return the calendar date from a date, datetime, or DD.MM.YYYY string."""
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    cleaned = normalize_text(value)
    try:
        day, month, year = (int(part) for part in cleaned.split("."))
        return date(year, month, day)
    except ValueError:
        logger.warning("Skipping invalid statement date")
        return None


def _validate_kyiv_local_time(candidate: datetime) -> datetime:
    """Reject nonexistent Kyiv local times during spring-forward DST transitions."""
    roundtrip = candidate.astimezone(UTC).astimezone(KYIV_TZ)
    if roundtrip.replace(tzinfo=None) != candidate.replace(tzinfo=None):
        msg = "Nonexistent Europe/Kyiv local time during DST transition."
        raise ValueError(msg)
    return candidate


def _is_ambiguous_kyiv_time(value: datetime) -> bool:
    """Return whether a Kyiv timestamp falls in a repeated fall-back DST hour."""
    first = value.replace(fold=0)
    second = value.replace(fold=1)
    return first.utcoffset() != second.utcoffset()


def parse_operation_at(value: object, *, fold: int = 0) -> datetime | None:
    """Return the operation timestamp in Europe/Kyiv, defaulting repeated DST hours to fold=0."""
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return _validate_kyiv_local_time(value.replace(tzinfo=KYIV_TZ, fold=fold))
        return value.astimezone(KYIV_TZ)
    text = normalize_text(value)
    match = _RE_OPERATION_AT.match(text)
    if match is None:
        return None
    parsed_day = parse_date(match.group(1))
    if parsed_day is None:
        return None
    hour, minute, second = (int(part) for part in match.group(2).split(":"))
    candidate = datetime(
        parsed_day.year,
        parsed_day.month,
        parsed_day.day,
        hour,
        minute,
        second,
        tzinfo=KYIV_TZ,
        fold=fold,
    )
    return _validate_kyiv_local_time(candidate)


def _in_order(first: datetime, second: datetime, *, oldest_first: bool) -> bool:
    """Return whether two UTC timestamps are in the target order."""
    return first <= second if oldest_first else first >= second


def _resolve_ambiguous_run(
    run: Sequence[Transaction],
    *,
    left_utc: datetime | None,
    right_utc: datetime | None,
    oldest_first: bool,
) -> list[Transaction]:
    """Assign DST folds across one contiguous ambiguous run to preserve monotonic order."""
    run_len = len(run)
    prefix_fold, suffix_fold = (0, 1) if oldest_first else (1, 0)
    prefix_utc = [tx.operation_at.replace(fold=prefix_fold).astimezone(UTC) for tx in run]
    suffix_utc = [tx.operation_at.replace(fold=suffix_fold).astimezone(UTC) for tx in run]

    def ordered(first: datetime | None, second: datetime | None) -> bool:
        return (
            first is None or second is None or _in_order(first, second, oldest_first=oldest_first)
        )

    prefix_ok = [True] * (run_len + 1)
    for split in range(1, run_len + 1):
        previous = left_utc if split == 1 else prefix_utc[split - 2]
        prefix_ok[split] = prefix_ok[split - 1] and ordered(previous, prefix_utc[split - 1])

    suffix_ok = [True] * (run_len + 1)
    for split in range(run_len - 1, -1, -1):
        following = right_utc if split == run_len - 1 else suffix_utc[split + 1]
        suffix_ok[split] = suffix_ok[split + 1] and ordered(suffix_utc[split], following)

    splits = range(run_len + 1) if not oldest_first else range(run_len, -1, -1)
    for split in splits:
        if not (prefix_ok[split] and suffix_ok[split]):
            continue
        before = left_utc if split == 0 else prefix_utc[split - 1]
        after = right_utc if split == run_len else suffix_utc[split]
        if not ordered(before, after):
            continue
        return [
            replace(
                tx,
                operation_at=tx.operation_at.replace(
                    fold=prefix_fold if idx < split else suffix_fold
                ),
            )
            for idx, tx in enumerate(run)
        ]
    return list(run)


def resolve_dst_folds(transactions: Sequence[Transaction]) -> tuple[Transaction, ...]:
    """Infer DST fold for ambiguous Kyiv fall-back timestamps from neighboring order.

    When neighbor timestamps do not disambiguate a repeated hour, keep fold=0.
    """
    if len(transactions) < 2:  # noqa: PLR2004
        return tuple(transactions)

    non_ambiguous = [
        tx.operation_at.astimezone(UTC)
        for tx in transactions
        if not _is_ambiguous_kyiv_time(tx.operation_at)
    ]
    if non_ambiguous and non_ambiguous[0] != non_ambiguous[-1]:
        oldest_first = non_ambiguous[0] < non_ambiguous[-1]
    else:
        oldest_first = balance_order_is_oldest_first(transactions) is True

    resolved = list(transactions)
    idx = 0
    while idx < len(resolved):
        if not _is_ambiguous_kyiv_time(resolved[idx].operation_at):
            idx += 1
            continue
        end = idx + 1
        while end < len(resolved) and _is_ambiguous_kyiv_time(resolved[end].operation_at):
            end += 1
        left_utc = resolved[idx - 1].operation_at.astimezone(UTC) if idx > 0 else None
        right_utc = resolved[end].operation_at.astimezone(UTC) if end < len(resolved) else None
        resolved[idx:end] = _resolve_ambiguous_run(
            resolved[idx:end],
            left_utc=left_utc,
            right_utc=right_utc,
            oldest_first=oldest_first,
        )
        idx = end

    return tuple(resolved)


def _parse_amount_string(value: str, *, exponent: int) -> Decimal:
    """Validate and parse a strict dot-decimal Monobank amount string."""
    cleaned = value.strip().replace("\u2212", "-")
    if "," in cleaned:
        msg = "Comma decimal or grouping separator is not allowed in amount strings."
        raise ValueError(msg)
    if exponent == 3:  # noqa: PLR2004
        matched = _RE_AMOUNT_3_GROUPED.match(cleaned) or _RE_AMOUNT_3_PLAIN.match(cleaned)
    else:
        matched = _RE_AMOUNT_2_GROUPED.match(cleaned) or _RE_AMOUNT_2_PLAIN.match(cleaned)
    if matched is None:
        msg = "Invalid amount string format."
        raise ValueError(msg)
    compact = cleaned.replace(" ", "").replace("\u00a0", "")
    try:
        dec = Decimal(compact)
    except ArithmeticError as exc:
        msg = "Invalid decimal amount."
        raise ValueError(msg) from exc
    if not dec.is_finite():
        msg = "Amount must be finite."
        raise ValueError(msg)
    return dec


def amount_to_minor(value: object, *, currency: str | None = None) -> int:
    """Convert an amount to currency minor units with half-up rounding."""
    exponent = currency_exponent(currency)
    if isinstance(value, str):
        dec = _parse_amount_string(value, exponent=exponent)
    elif isinstance(value, (int, float, Decimal)) and not isinstance(value, bool):
        try:
            dec = Decimal(str(value))
        except ArithmeticError as exc:
            msg = "Invalid numeric amount."
            raise ValueError(msg) from exc
        if not dec.is_finite():
            msg = "Amount must be finite."
            raise ValueError(msg)
    else:
        msg = "Expected a string or a number for the amount."
        raise TypeError(msg)

    scale = Decimal(10) ** exponent
    try:
        scaled = (dec * scale).quantize(Decimal(1), rounding=ROUND_HALF_UP)
    except ArithmeticError as exc:
        msg = "Amount overflow during minor-unit conversion."
        raise ValueError(msg) from exc
    if not scaled.is_finite():
        msg = "Amount must be finite."
        raise ValueError(msg)
    return int(scaled)


def _parse_optional_minor(value: object, *, currency: str | None = None) -> int | None:
    """Convert a cell value to minor units or return None for dash placeholders."""
    if value is None:
        return None
    if isinstance(value, str):
        text = normalize_text(value)
        if text in _DASH_VALUES:
            return None
        return amount_to_minor(text, currency=currency)
    return amount_to_minor(value, currency=currency)


def _parse_mcc(value: object) -> int | None:
    """Parse an optional Merchant Category Code from int, integer float, or text."""
    if value is None:
        return None
    if isinstance(value, bool):
        msg = "Invalid boolean MCC value."
        raise TypeError(msg)
    if isinstance(value, int):
        if value < 0:
            msg = "MCC value must be non-negative."
            raise ValueError(msg)
        return value
    if isinstance(value, float):
        if not math.isfinite(value) or not value.is_integer() or value < 0:
            msg = "Invalid float MCC value."
            raise ValueError(msg)
        return int(value)
    text = normalize_text(value)
    if text in _DASH_VALUES:
        return None
    if _RE_MCC_INT.match(text):
        return int(text)
    float_match = _RE_MCC_FLOAT_INT.match(text)
    if float_match is not None:
        return int(float_match.group(1))
    msg = "Invalid MCC cell value."
    raise ValueError(msg)


def _parse_exchange_rate(value: object) -> str | None:
    """Parse an optional exchange rate string."""
    if value is None:
        return None
    text = normalize_text(value)
    if text in _DASH_VALUES:
        return None
    return text


def _parse_iso_currency(value: object) -> str | None:
    """Parse an optional three-letter ISO currency code from a cell."""
    if value is None:
        return None
    text = normalize_text(value).upper()
    if text in _DASH_VALUES:
        return None
    if _RE_ISO_CURRENCY.match(text):
        return text
    msg = "Invalid ISO currency code."
    raise ValueError(msg)


def build_transaction(cells: Sequence[object], *, currency: Currency) -> Transaction | None:
    """Build a Transaction from a 10-column Monobank statement row."""
    if len(cells) < EXPECTED_COLUMNS:
        return None
    operation_at = parse_operation_at(cells[0])
    if operation_at is None:
        return None
    amount = _parse_optional_minor(cells[3], currency=currency)
    if amount is None:
        return None

    details = normalize_text(cells[1]) or "Monobank"
    mcc = _parse_mcc(cells[2])
    original_currency = _parse_iso_currency(cells[5])
    original_amount = _parse_optional_minor(cells[4], currency=original_currency)
    if (original_amount is None) != (original_currency is None):
        msg = "Incomplete original amount and currency pair."
        raise ValueError(msg)

    exchange_rate = _parse_exchange_rate(cells[6])
    commission = _parse_optional_minor(cells[7], currency=currency) or 0
    cashback = _parse_optional_minor(cells[8], currency=currency) or 0
    balance = _parse_optional_minor(cells[9], currency=currency)

    return Transaction(
        date=operation_at.date(),
        operation_at=operation_at,
        details=details,
        mcc=mcc,
        amount=amount,
        currency=currency,
        original_amount=original_amount,
        original_currency=original_currency,
        exchange_rate=exchange_rate,
        commission=commission,
        cashback=cashback,
        balance=balance,
    )


def _extract_summary_field(line: str) -> tuple[str, int, Currency] | None:
    """Extract a named summary amount and supported card currency from a header line."""
    for prefix, field_name in _SUMMARY_PREFIXES:
        if not line.startswith(prefix):
            continue
        match = _RE_HEADER_AMOUNT.search(line)
        if match is None:
            return None
        raw_currency = match.group(2)
        parsed_currency = parse_currency(raw_currency)
        if parsed_currency is None:
            msg = f"Unsupported card currency in statement summary: {raw_currency}"
            raise ValueError(msg)
        return (
            field_name,
            amount_to_minor(match.group(1), currency=parsed_currency),
            parsed_currency,
        )
    return None


def _extract_period(line: str) -> tuple[date, date] | None:
    """Extract the statement period start and end dates from a header line."""
    period_match = _RE_PERIOD.search(line)
    if period_match is None:
        return None
    start = parse_date(period_match.group(1))
    end = parse_date(period_match.group(2))
    if start is None or end is None:
        return None
    return (start, end)


def _extract_generated_at(line: str) -> date | None:
    """Extract the statement generation date from a header line."""
    date_match = _RE_DATE.search(line)
    return parse_date(date_match.group(1)) if date_match is not None else None


def _extract_iban(line: str) -> str | None:
    """Extract an IBAN from a header line."""
    iban_match = RE_IBAN.search(line)
    return iban_match.group(1) if iban_match is not None else None


def parse_header_summary(
    header_lines: Sequence[str],
    *,
    fallback_currency: Currency | None = None,
) -> tuple[StatementSummary | None, Currency | None]:
    """Extract non-PII account metadata and balances from statement header lines."""
    iban: str | None = None
    detected_currency: Currency | None = fallback_currency
    period: tuple[date, date] | None = None
    generated_at: date | None = None
    amounts: dict[str, int] = {}

    for raw in header_lines:
        line = normalize_text(raw)
        if not line:
            continue
        if line.startswith("Рух коштів по картці від"):
            generated_at = _extract_generated_at(line) or generated_at
        elif line.startswith("Рахунок"):
            iban = _extract_iban(line) or iban
        elif line.startswith("Період"):
            period = _extract_period(line) or period
        elif (matched := _extract_summary_field(line)) is not None:
            field_name, value, line_currency = matched
            if detected_currency is not None and line_currency != detected_currency:
                msg = "Conflicting card currencies in statement header."
                raise ValueError(msg)
            detected_currency = line_currency
            amounts[field_name] = value

    if (
        iban is None
        or detected_currency is None
        or period is None
        or "opening_balance" not in amounts
        or "closing_balance" not in amounts
    ):
        return (None, detected_currency)

    return (
        StatementSummary(
            account_iban=iban,
            currency=detected_currency,
            period_start=period[0],
            period_end=period[1],
            generated_at=generated_at,
            opening_balance=amounts["opening_balance"],
            closing_balance=amounts["closing_balance"],
            credit_limit=amounts.get("credit_limit"),
            debt=amounts.get("debt"),
            total_expenses=amounts.get("total_expenses"),
            total_income=amounts.get("total_income"),
        ),
        detected_currency,
    )
