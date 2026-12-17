"""Test Monobank CSV statement parsing, number/currency rules, DST, and balance checks."""

from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

import pytest

from monobank_parser import (
    Statement,
    StatementSummary,
    Transaction,
    parse_csv,
    parse_statement,
    parse_statement_csv_text,
)
from monobank_parser._common import KYIV_TZ, amount_to_minor, parse_operation_at

CSV_HEADER = (
    '"Дата i час операції","Деталі операції",MCC,"Сума в валюті картки (UAH)",'
    '"Сума в валюті операції",Валюта,Курс,"Сума комісій (UAH)",'
    '"Сума кешбеку (UAH)","Залишок після операції"\n'
)

SAMPLE_CSV = (
    CSV_HEADER
    + '"14.12.2026 09:47:37",DEMO RIDE,4121,-92.0,-92.0,UAH,—,—,0.69,14908.00\n'
    + '"12.12.2026 15:50:17","DEMO TOPUP",4829,-520.0,-520.0,UAH,—,20.0,—,15000.00\n'
    + '"10.12.2026 10:00:00",DEMO STORE,5411,-920.61,-18.6,EUR,49.4951,—,—,15520.00\n'
    + '"01.12.2026 08:00:00",DEMO DEPOSIT,4829,10000.0,10000.0,UAH,—,—,—,16440.61\n'
)


def test_parse_csv_text_extracts_transactions_and_summary() -> None:
    """Parse synthetic Monobank CSV rows and verify running balances."""
    statement = parse_statement_csv_text(SAMPLE_CSV)

    assert len(statement.transactions) == 4
    assert statement.is_balanced()
    assert statement.summary is not None
    assert statement.summary.account_iban is None
    assert statement.summary.currency == "UAH"
    assert statement.summary.period_start == date(2026, 12, 1)
    assert statement.summary.period_end == date(2026, 12, 14)
    assert statement.summary.opening_balance == 644061
    assert statement.summary.closing_balance == 1490800

    first = statement.transactions[0]
    assert first.date == date(2026, 12, 14)
    assert first.operation_at == datetime(2026, 12, 14, 9, 47, 37, tzinfo=KYIV_TZ)
    assert first.details == "DEMO RIDE"
    assert first.mcc == 4121
    assert first.amount == -9200
    assert first.cashback == 69
    assert first.commission == 0
    assert first.balance == 1490800

    foreign = statement.transactions[2]
    assert foreign.original_amount == -1860
    assert foreign.original_currency == "EUR"
    assert foreign.exchange_rate == "49.4951"

    commission_row = statement.transactions[1]
    assert commission_row.commission == 2000


def test_csv_reconciles_same_second_rows_in_source_order() -> None:
    """Validate tied CSV rows without changing their output order."""
    text = (
        CSV_HEADER
        + '"14.12.2026 12:00:00",NEW,5411,-1,-1,UAH,—,—,—,93\n'
        + '"14.12.2026 11:00:00",FIRST,5411,-3,-3,UAH,—,—,—,96\n'
        + '"14.12.2026 11:00:00",SECOND,5411,-2,-2,UAH,—,—,—,94\n'
        + '"14.12.2026 10:00:00",OLD,5411,-1,-1,UAH,—,—,—,99\n'
    )
    statement = parse_statement_csv_text(text)
    assert statement.is_balanced()
    assert [tx.details for tx in statement.transactions] == ["NEW", "FIRST", "SECOND", "OLD"]


def test_csv_derives_balances_from_tied_endpoint_group() -> None:
    """Derive endpoints from a proven balance path when all timestamps match."""
    text = (
        CSV_HEADER
        + '"14.12.2026 11:00:00",FIRST,5411,-1,-1,UAH,—,—,—,9\n'
        + '"14.12.2026 11:00:00",THIRD,5411,-1,-1,UAH,—,—,—,7\n'
        + '"14.12.2026 11:00:00",SECOND,5411,-1,-1,UAH,—,—,—,8\n'
    )
    statement = parse_statement_csv_text(text)
    assert statement.summary is not None
    assert statement.summary.opening_balance == 1000
    assert statement.summary.closing_balance == 700
    assert statement.is_balanced()
    assert [tx.details for tx in statement.transactions] == ["FIRST", "THIRD", "SECOND"]


def test_parse_csv_file_with_bom(tmp_path: Path) -> None:
    """Handle UTF-8 BOM when reading a CSV statement file."""
    csv_path = tmp_path / "statement.csv"
    csv_path.write_text("\ufeff" + SAMPLE_CSV, encoding="utf-8")

    transactions = parse_csv(csv_path)
    statement = parse_statement(csv_path)

    assert len(transactions) == 4
    assert statement.is_balanced()


def test_parse_csv_detects_unbalanced_running_balance() -> None:
    """Report unbalanced when sequential CSV running balances disagree."""
    broken_csv = (
        CSV_HEADER
        + '"14.12.2026 09:47:37",DEMO A,4121,-100.0,-100.0,UAH,—,—,—,950.00\n'
        + '"13.12.2026 09:47:37",DEMO B,4121,1000.0,1000.0,UAH,—,—,—,1000.00\n'
    )
    statement = parse_statement_csv_text(broken_csv)
    assert not statement.is_balanced()


def test_parse_csv_empty_and_invalid_headers() -> None:
    """Return an empty statement for blank CSV and require all 10 Monobank header columns."""
    assert parse_statement_csv_text("").transactions == ()

    with pytest.raises(ValueError, match="Monobank statement header"):
        parse_statement_csv_text("col1,col2\n1,2\n")

    partial_header = (
        '"Дата i час операції","Деталі операції",BAD,BAD,BAD,BAD,BAD,BAD,BAD,BAD\n'
        '"14.12.2026 09:47:37",DEMO,4121,-10.0,-10.0,UAH,—,—,—,90.00\n'
    )
    with pytest.raises(ValueError, match="Monobank statement header"):
        parse_statement_csv_text(partial_header)


def test_parse_csv_raises_with_row_number_on_malformed_row() -> None:
    """Raise ValueError naming the failing row number instead of dropping bad rows."""
    bad_csv = (
        CSV_HEADER
        + '"14.12.2026 09:47:37",DEMO OK,4121,-10.0,-10.0,UAH,—,—,—,90.00\n'
        + '"not-a-date",DEMO BAD,4121,-10.0,-10.0,UAH,—,—,—,80.00\n'
    )
    with pytest.raises(ValueError, match="row 3"):
        parse_statement_csv_text(bad_csv)


def test_amount_to_minor_strict_validation_and_unicode_minus() -> None:
    """Accept dot decimals with space/NBSP grouping and Unicode minus; reject bad formats."""
    assert amount_to_minor("\u22121\u00a0234.56") == -123456
    assert amount_to_minor("1 234 567.89") == 123456789
    assert amount_to_minor("1500", currency="JPY") == 1500
    assert amount_to_minor("-12.345", currency="KWD") == -12345

    for invalid in ("-92,00", "1,234.56", "Infinity", "-Infinity", "NaN", "1e10", "12 34.56"):
        with pytest.raises(ValueError, match=r"amount|Comma|finite|Invalid"):
            amount_to_minor(invalid)

    for non_finite in (
        float("inf"),
        float("-inf"),
        float("nan"),
        Decimal("Infinity"),
        Decimal("NaN"),
    ):
        with pytest.raises(ValueError, match="finite"):
            amount_to_minor(non_finite)

    with pytest.raises(ValueError, match="overflow"):
        amount_to_minor(Decimal("1e1000000000"))


def test_foreign_currency_exponents_and_incomplete_pairs() -> None:
    """Apply ISO 4217 exponents (JPY=0, KWD=3) and reject incomplete foreign pairs."""
    fx_csv = (
        CSV_HEADER
        + '"14.12.2026 10:00:00",TOKYO SHOP,5411,-400.00,-1500,JPY,0.2667,—,—,600.00\n'
        + '"13.12.2026 10:00:00",KUWAIT SHOP,5411,-100.00,-0.755,KWD,132.45,—,—,1000.00\n'
    )
    statement = parse_statement_csv_text(fx_csv)
    assert statement.transactions[0].original_amount == -1500
    assert statement.transactions[0].original_currency == "JPY"
    assert statement.transactions[1].original_amount == -755
    assert statement.transactions[1].original_currency == "KWD"

    incomplete_csv = (
        CSV_HEADER + '"14.12.2026 10:00:00",BAD FX,5411,-100.00,-10.00,—,—,—,—,900.00\n'
    )
    with pytest.raises(ValueError, match="row 2"):
        parse_statement_csv_text(incomplete_csv)


def test_float_mcc_and_unknown_card_currency() -> None:
    """Parse float MCC strings like 5411.0 and reject unknown card currencies."""
    csv_text = CSV_HEADER + '"14.12.2026 10:00:00",DEMO,5411.0,-10.0,-10.0,UAH,—,—,—,90.00\n'
    statement = parse_statement_csv_text(csv_text)
    assert statement.transactions[0].mcc == 5411

    bad_header = CSV_HEADER.replace("(UAH)", "(GBP)")
    with pytest.raises(ValueError, match="Unsupported card currency"):
        parse_statement_csv_text(bad_header)


def test_kyiv_dst_spring_forward_and_fall_back() -> None:
    """Reject nonexistent spring-forward times and infer fall-back DST fold from order."""
    with pytest.raises(ValueError, match="Nonexistent Europe/Kyiv local time"):
        parse_operation_at("30.03.2025 03:30:00")

    fallback_csv = (
        CSV_HEADER
        + '"26.10.2025 04:10:00",AFTER FALLBACK,5411,-10.0,-10.0,UAH,—,—,—,70.00\n'
        + '"26.10.2025 03:30:00",SECOND 0330,5411,-10.0,-10.0,UAH,—,—,—,80.00\n'
        + '"26.10.2025 03:45:00",FIRST 0345,5411,-10.0,-10.0,UAH,—,—,—,90.00\n'
        + '"26.10.2025 02:50:00",BEFORE FALLBACK,5411,-10.0,-10.0,UAH,—,—,—,100.00\n'
    )
    statement = parse_statement_csv_text(fallback_csv)
    assert statement.transactions[1].operation_at.fold == 1
    assert statement.transactions[1].operation_at.isoformat() == "2025-10-26T03:30:00+02:00"
    assert statement.transactions[2].operation_at.fold == 0
    assert statement.transactions[2].operation_at.isoformat() == "2025-10-26T03:45:00+03:00"


def test_is_balanced_oldest_first_missing_middle_balance_and_anchors() -> None:
    """Verify oldest-first statements, missing middle running balances, and summary anchors."""
    t1 = Transaction(
        date=date(2026, 12, 1),
        operation_at=datetime(2026, 12, 1, 8, 0, 0, tzinfo=KYIV_TZ),
        details="T1",
        mcc=4829,
        amount=50000,
        balance=150000,
    )
    t2_missing_bal = Transaction(
        date=date(2026, 12, 2),
        operation_at=datetime(2026, 12, 2, 8, 0, 0, tzinfo=KYIV_TZ),
        details="T2",
        mcc=5411,
        amount=-20000,
        balance=None,
    )
    t3 = Transaction(
        date=date(2026, 12, 3),
        operation_at=datetime(2026, 12, 3, 8, 0, 0, tzinfo=KYIV_TZ),
        details="T3",
        mcc=5411,
        amount=-10000,
        balance=120000,
    )
    summary = StatementSummary(
        account_iban=None,
        currency="UAH",
        period_start=date(2026, 12, 1),
        period_end=date(2026, 12, 3),
        opening_balance=100000,
        closing_balance=120000,
    )

    assert Statement(transactions=(t1, t2_missing_bal, t3), summary=summary).is_balanced()
    assert Statement(transactions=(t3, t2_missing_bal, t1), summary=summary).is_balanced()

    bad_t3 = Transaction(
        date=date(2026, 12, 3),
        operation_at=datetime(2026, 12, 3, 8, 0, 0, tzinfo=KYIV_TZ),
        details="T3",
        mcc=5411,
        amount=-10000,
        balance=125000,
    )
    assert not Statement(transactions=(t1, t2_missing_bal, bad_t3), summary=summary).is_balanced()

    bad_anchor_summary = StatementSummary(
        account_iban=None,
        currency="UAH",
        period_start=date(2026, 12, 1),
        period_end=date(2026, 12, 3),
        opening_balance=90000,
        closing_balance=110000,
    )
    assert not Statement(
        transactions=(t1, t2_missing_bal, t3), summary=bad_anchor_summary
    ).is_balanced()


def test_parse_csv_repeated_dst_hour_newest_first() -> None:
    """Derive correct opening and closing balances for a newest-first repeated DST hour CSV."""
    repeated_hour_csv = (
        CSV_HEADER
        + '"26.10.2025 03:30:00",SECOND 0330,5411,-10.0,-10.0,UAH,—,—,—,80.00\n'
        + '"26.10.2025 03:45:00",FIRST 0345,5411,-10.0,-10.0,UAH,—,—,—,90.00\n'
    )
    statement = parse_statement_csv_text(repeated_hour_csv)

    assert statement.transactions[0].operation_at.isoformat() == "2025-10-26T03:30:00+02:00"
    assert statement.transactions[1].operation_at.isoformat() == "2025-10-26T03:45:00+03:00"
    assert statement.summary is not None
    assert statement.summary.opening_balance == 10000
    assert statement.summary.closing_balance == 8000
    assert statement.is_balanced()


def test_parse_csv_repeated_dst_hour_oldest_first() -> None:
    """Derive correct opening and closing balances for an oldest-first repeated DST hour CSV."""
    repeated_hour_csv = (
        CSV_HEADER
        + '"26.10.2025 02:40:00",BEFORE 1,5411,-10.0,-10.0,UAH,—,—,—,110.00\n'
        + '"26.10.2025 02:50:00",BEFORE 2,5411,-10.0,-10.0,UAH,—,—,—,100.00\n'
        + '"26.10.2025 03:45:00",FIRST 0345,5411,-10.0,-10.0,UAH,—,—,—,90.00\n'
        + '"26.10.2025 03:30:00",SECOND 0330,5411,-10.0,-10.0,UAH,—,—,—,80.00\n'
    )
    statement = parse_statement_csv_text(repeated_hour_csv)

    assert statement.transactions[2].operation_at.isoformat() == "2025-10-26T03:45:00+03:00"
    assert statement.transactions[3].operation_at.isoformat() == "2025-10-26T03:30:00+02:00"
    assert statement.summary is not None
    assert statement.summary.opening_balance == 12000
    assert statement.summary.closing_balance == 8000
    assert statement.is_balanced()


def test_parse_csv_equal_timestamps_oldest_and_newest_first() -> None:
    """Infer order from running balances when all CSV rows share one timestamp."""
    oldest_first_csv = (
        CSV_HEADER
        + '"14.12.2026 09:47:37",FIRST,5411,-10.0,-10.0,UAH,—,—,—,90.00\n'
        + '"14.12.2026 09:47:37",SECOND,5411,-10.0,-10.0,UAH,—,—,—,80.00\n'
    )
    oldest_first = parse_statement_csv_text(oldest_first_csv)

    assert oldest_first.summary is not None
    assert oldest_first.summary.opening_balance == 10000
    assert oldest_first.summary.closing_balance == 8000
    assert oldest_first.is_balanced()

    newest_first_csv = (
        CSV_HEADER
        + '"14.12.2026 09:47:37",SECOND,5411,-10.0,-10.0,UAH,—,—,—,80.00\n'
        + '"14.12.2026 09:47:37",FIRST,5411,-10.0,-10.0,UAH,—,—,—,90.00\n'
    )
    newest_first = parse_statement_csv_text(newest_first_csv)

    assert newest_first.summary is not None
    assert newest_first.summary.opening_balance == 10000
    assert newest_first.summary.closing_balance == 8000
    assert newest_first.is_balanced()


def test_parse_csv_with_all_dash_balances_is_not_balanced() -> None:
    """Parse a CSV with dash placeholders in every balance cell and mark it unbalanced."""
    dash_balance_csv = (
        CSV_HEADER
        + '"14.12.2026 09:47:37",DEMO RIDE,4121,-92.0,-92.0,UAH,—,—,0.69,-\n'
        + '"01.12.2026 08:00:00",DEMO DEPOSIT,4829,1000.0,1000.0,UAH,—,—,—,-\n'
    )
    statement = parse_statement_csv_text(dash_balance_csv)

    assert len(statement.transactions) == 2
    assert all(tx.balance is None for tx in statement.transactions)
    assert statement.summary is not None
    assert statement.summary.opening_balance is None
    assert statement.summary.closing_balance is None
    assert not statement.is_balanced()


def test_parse_csv_conflicting_currency_override_raises() -> None:
    """Reject a currency override that conflicts with the CSV header currency."""
    with pytest.raises(ValueError, match="conflicts"):
        parse_statement_csv_text(SAMPLE_CSV, currency="USD")
    statement = parse_statement_csv_text(SAMPLE_CSV, currency="UAH")
    assert statement.summary is not None
    assert statement.summary.currency == "UAH"


def test_parse_csv_repeated_hour_only_oldest_first_is_balanced() -> None:
    """Choose fold direction from running balances when every row is in the repeated hour."""
    csv_text = (
        CSV_HEADER
        + '"26.10.2025 03:30:00",FIRST,5411,-10.0,-10.0,UAH,—,—,—,90.00\n'
        + '"26.10.2025 03:45:00",SECOND,5411,-10.0,-10.0,UAH,—,—,—,80.00\n'
    )
    statement = parse_statement_csv_text(csv_text)

    assert [tx.operation_at.isoformat() for tx in statement.transactions] == [
        "2025-10-26T03:30:00+03:00",
        "2025-10-26T03:45:00+03:00",
    ]
    assert statement.summary is not None
    assert statement.summary.opening_balance == 10000
    assert statement.summary.closing_balance == 8000
    assert statement.is_balanced()


def test_parse_csv_repeated_hour_only_newest_first_is_balanced() -> None:
    """Keep newest-first verification for repeated-hour-only rows."""
    csv_text = (
        CSV_HEADER
        + '"26.10.2025 03:45:00",SECOND,5411,-10.0,-10.0,UAH,—,—,—,80.00\n'
        + '"26.10.2025 03:30:00",FIRST,5411,-10.0,-10.0,UAH,—,—,—,90.00\n'
    )
    statement = parse_statement_csv_text(csv_text)

    assert statement.summary is not None
    assert statement.summary.opening_balance == 10000
    assert statement.summary.closing_balance == 8000
    assert statement.is_balanced()
