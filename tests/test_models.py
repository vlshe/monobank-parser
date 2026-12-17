"""Test statement domain models, ordering rules, and balance verification."""

import datetime as dt
import sys
from zoneinfo import ZoneInfo

import pytest

from monobank_parser import parse_statement_csv_text
from monobank_parser.models import Statement, StatementSummary, Transaction, is_oldest_first

KYIV_TZ = ZoneInfo("Europe/Kyiv")


def _make_tx(
    operation_at: dt.datetime,
    amount: int,
    balance: int | None = None,
) -> Transaction:
    """Create a synthetic transaction for model tests."""
    return Transaction(
        date=operation_at.date(),
        operation_at=operation_at,
        details="TEST",
        mcc=5411,
        amount=amount,
        balance=balance,
    )


def _make_summary(
    *,
    opening_balance: int | None = None,
    closing_balance: int | None = None,
) -> StatementSummary:
    """Create a synthetic statement summary for model tests."""
    day = dt.date(2026, 10, 25)
    return StatementSummary(
        account_iban=None,
        currency="UAH",
        period_start=day,
        period_end=day,
        opening_balance=opening_balance,
        closing_balance=closing_balance,
    )


def test_is_oldest_first_basic_and_short_sequences() -> None:
    """Return True for ascending UTC timestamps and False for descending or short inputs."""
    earlier = dt.datetime(2026, 12, 1, 10, 0, tzinfo=KYIV_TZ)
    later = dt.datetime(2026, 12, 1, 11, 0, tzinfo=KYIV_TZ)
    tx_earlier = _make_tx(earlier, -100, 900)
    tx_later = _make_tx(later, -100, 800)

    assert not is_oldest_first(())
    assert not is_oldest_first((tx_earlier,))
    assert is_oldest_first((tx_earlier, tx_later))
    assert not is_oldest_first((tx_later, tx_earlier))


def test_is_oldest_first_repeated_dst_hour_uses_utc() -> None:
    """Compare endpoints in UTC when local wall time disagrees during DST fallback."""
    earlier_utc = dt.datetime(2026, 10, 25, 3, 45, tzinfo=KYIV_TZ, fold=0)
    later_utc = dt.datetime(2026, 10, 25, 3, 30, tzinfo=KYIV_TZ, fold=1)

    assert later_utc < earlier_utc
    assert later_utc.astimezone(dt.UTC) > earlier_utc.astimezone(dt.UTC)

    newest_first_run = (
        _make_tx(later_utc, -10, 80),
        _make_tx(earlier_utc, -10, 90),
    )
    oldest_first_run = tuple(reversed(newest_first_run))

    assert not is_oldest_first(newest_first_run)
    assert is_oldest_first(oldest_first_run)


def test_is_oldest_first_tie_decided_by_running_balances() -> None:
    """Use consecutive running balances to break UTC timestamp ties."""
    ts = dt.datetime(2026, 12, 1, 12, 0, tzinfo=KYIV_TZ)
    oldest_first_tie = (
        _make_tx(ts, -10, 90),
        _make_tx(ts, -10, 80),
    )
    newest_first_tie = (
        _make_tx(ts, -10, 80),
        _make_tx(ts, -10, 90),
    )
    gap_oldest_first_tie = (
        _make_tx(ts, -10, 90),
        _make_tx(ts, -5, None),
        _make_tx(ts, -5, 80),
    )

    assert is_oldest_first(oldest_first_tie)
    assert oldest_first_tie[0].balance is not None
    assert oldest_first_tie[0].balance - oldest_first_tie[0].amount == 100
    assert not is_oldest_first(newest_first_tie)
    assert is_oldest_first(gap_oldest_first_tie)


def test_is_oldest_first_tie_defaults_to_newest_first() -> None:
    """Return False on UTC ties with no evidence, ambiguous balances, or invalid balances."""
    ts = dt.datetime(2026, 12, 1, 12, 0, tzinfo=KYIV_TZ)
    no_balances = (_make_tx(ts, -10, None), _make_tx(ts, -10, None))
    single_balance = (_make_tx(ts, -10, 90), _make_tx(ts, -10, None))
    both_fit = (_make_tx(ts, 0, 100), _make_tx(ts, 0, 100))
    neither_fits = (_make_tx(ts, -10, 90), _make_tx(ts, -10, 50))

    assert not is_oldest_first(no_balances)
    assert not is_oldest_first(single_balance)
    assert not is_oldest_first(both_fit)
    assert not is_oldest_first(neither_fits)


def test_statement_is_balanced_repeated_dst_hour_newest_first() -> None:
    """Verify running balances in UTC order during the repeated DST hour."""
    earlier_utc = dt.datetime(2026, 10, 25, 3, 45, tzinfo=KYIV_TZ, fold=0)
    later_utc = dt.datetime(2026, 10, 25, 3, 30, tzinfo=KYIV_TZ, fold=1)

    valid_statement = Statement(
        transactions=(
            _make_tx(later_utc, -10, 80),
            _make_tx(earlier_utc, -10, 90),
        ),
        summary=_make_summary(opening_balance=100, closing_balance=80),
    )
    broken_statement = Statement(
        transactions=(
            _make_tx(later_utc, -10, 90),
            _make_tx(earlier_utc, -10, 80),
        ),
        summary=_make_summary(opening_balance=100, closing_balance=80),
    )

    assert valid_statement.is_balanced()
    assert not broken_statement.is_balanced()


@pytest.mark.parametrize("reverse", [False, True])
def test_statement_reconciles_mixed_order_within_timestamp(*, reverse: bool) -> None:
    """Reconcile tied rows regardless of their source order."""
    earlier = dt.datetime(2026, 12, 1, 10, tzinfo=KYIV_TZ)
    tied = dt.datetime(2026, 12, 1, 11, tzinfo=KYIV_TZ)
    later = dt.datetime(2026, 12, 1, 12, tzinfo=KYIV_TZ)
    transactions = (
        _make_tx(earlier, -10, 990),
        _make_tx(tied, -30, 960),
        _make_tx(tied, -20, 940),
        _make_tx(later, -10, 930),
    )
    statement = Statement(
        transactions=tuple(reversed(transactions)) if reverse else transactions,
        summary=_make_summary(opening_balance=1000, closing_balance=930),
    )
    scrambled = (
        statement.transactions[0],
        statement.transactions[2],
        statement.transactions[1],
        statement.transactions[3],
    )
    assert Statement(transactions=scrambled, summary=statement.summary).is_balanced()


def test_statement_rejects_timestamp_inversion_during_tie_repair() -> None:
    """Reject a balance path that requires nonchronological timestamps."""
    first = dt.datetime(2026, 12, 1, 10, tzinfo=KYIV_TZ)
    middle = dt.datetime(2026, 12, 1, 11, tzinfo=KYIV_TZ)
    last = dt.datetime(2026, 12, 1, 12, tzinfo=KYIV_TZ)
    statement = Statement(
        transactions=(
            _make_tx(first, -10, 90),
            _make_tx(last, -10, 70),
            _make_tx(last, -10, 80),
            _make_tx(middle, -10, 60),
        ),
        summary=_make_summary(opening_balance=100, closing_balance=60),
    )
    assert not statement.is_balanced()


def test_statement_reconciles_tied_cycle_using_next_balance() -> None:
    """Use the next known balance to constrain an unanchored cycle."""
    tied = dt.datetime(2026, 12, 1, 10, tzinfo=KYIV_TZ)
    later = dt.datetime(2026, 12, 1, 11, tzinfo=KYIV_TZ)
    statement = Statement(
        transactions=(
            _make_tx(tied, 10, 100),
            _make_tx(tied, -10, 90),
            _make_tx(later, -5, 95),
        ),
        summary=_make_summary(),
    )
    assert statement.is_balanced()


def test_statement_reconciles_tied_group_with_missing_balance() -> None:
    """Place an unrecorded balance between matching known balances."""
    ts = dt.datetime(2026, 12, 1, 12, tzinfo=KYIV_TZ)
    statement = Statement(
        transactions=(
            _make_tx(ts, -10, 90),
            _make_tx(ts, -10, 70),
            _make_tx(ts, -10, None),
        ),
        summary=_make_summary(opening_balance=100, closing_balance=70),
    )
    assert statement.is_balanced()


def test_statement_reconciles_large_tied_group() -> None:
    """Reconcile a large group without permutation search."""
    earlier = dt.datetime(2026, 12, 1, 10, tzinfo=KYIV_TZ)
    tied = dt.datetime(2026, 12, 1, 11, tzinfo=KYIV_TZ)
    later = dt.datetime(2026, 12, 1, 12, tzinfo=KYIV_TZ)
    group = tuple(_make_tx(tied, -1, 999 - i) for i in range(1000))
    statement = Statement(
        transactions=(_make_tx(earlier, 0, 1000), *reversed(group), _make_tx(later, 0, 0)),
        summary=_make_summary(opening_balance=1000, closing_balance=0),
    )
    assert statement.is_balanced()


def test_statement_reconciles_tied_balances_with_colliding_hashes() -> None:
    """Reconcile large integer balances without relying on integer hashes."""
    earlier = dt.datetime(2026, 12, 1, 10, tzinfo=KYIV_TZ)
    tied = dt.datetime(2026, 12, 1, 11, tzinfo=KYIV_TZ)
    later = dt.datetime(2026, 12, 1, 12, tzinfo=KYIV_TZ)
    step = sys.hash_info.modulus
    opening = 256 * step
    group = tuple(_make_tx(tied, -step, opening - (i + 1) * step) for i in range(256))
    statement = Statement(
        transactions=(_make_tx(earlier, 0, opening), *reversed(group), _make_tx(later, 0, 0)),
        summary=_make_summary(opening_balance=opening, closing_balance=0),
    )
    assert statement.is_balanced()


def test_statement_rejects_disconnected_tied_balance_paths() -> None:
    """Reject tied rows that cannot form one balance path."""
    ts = dt.datetime(2026, 12, 1, 12, tzinfo=KYIV_TZ)
    statement = Statement(
        transactions=(
            _make_tx(ts, -10, 90),
            _make_tx(ts, -10, 80),
            _make_tx(ts, 0, 50),
        ),
        summary=_make_summary(opening_balance=100, closing_balance=80),
    )
    assert not statement.is_balanced()


def test_statement_is_balanced_timestamp_ties() -> None:
    """Check tied timestamp orders against running balances and summary anchors."""
    ts = dt.datetime(2026, 12, 1, 12, 0, tzinfo=KYIV_TZ)
    summary = _make_summary(opening_balance=100, closing_balance=80)

    oldest_first_stmt = Statement(
        transactions=(_make_tx(ts, -10, 90), _make_tx(ts, -10, 80)),
        summary=summary,
    )
    newest_first_stmt = Statement(
        transactions=(_make_tx(ts, -10, 80), _make_tx(ts, -10, 90)),
        summary=summary,
    )
    neither_stmt = Statement(
        transactions=(_make_tx(ts, -10, 90), _make_tx(ts, -10, 50)),
        summary=summary,
    )

    assert oldest_first_stmt.is_balanced()
    assert newest_first_stmt.is_balanced()
    assert not neither_stmt.is_balanced()


def test_statement_is_balanced_tied_timestamps_with_one_known_balance() -> None:
    """Accept file order when one known balance matches independent summary anchors."""
    ts = dt.datetime(2026, 12, 1, 12, 0, tzinfo=KYIV_TZ)
    statement = Statement(
        transactions=(_make_tx(ts, -10, 90), _make_tx(ts, -10, None)),
        summary=_make_summary(opening_balance=100, closing_balance=80),
    )

    assert statement.is_balanced()


@pytest.mark.parametrize(
    ("first_balance", "last_balance"),
    [(90, None), (None, 80)],
    ids=["first-balance", "last-balance"],
)
@pytest.mark.parametrize(
    ("opening_balance", "closing_balance"),
    [(100, 80), (100, None), (None, 80)],
    ids=["both-anchors", "opening-only", "closing-only"],
)
@pytest.mark.parametrize("reverse", [False, True], ids=["oldest-first", "newest-first"])
def test_statement_is_balanced_equal_utc_timestamps_with_one_balance(
    first_balance: int | None,
    last_balance: int | None,
    opening_balance: int | None,
    closing_balance: int | None,
    *,
    reverse: bool,
) -> None:
    """Reconcile either file order when timestamps represent the same UTC instant."""
    local_ts = dt.datetime(2026, 10, 25, 3, 30, tzinfo=KYIV_TZ, fold=0)
    utc_ts = dt.datetime(2026, 10, 25, 0, 30, tzinfo=dt.UTC)
    transactions = (_make_tx(local_ts, -10, first_balance), _make_tx(utc_ts, -10, last_balance))
    statement = Statement(
        transactions=tuple(reversed(transactions)) if reverse else transactions,
        summary=_make_summary(opening_balance=opening_balance, closing_balance=closing_balance),
    )

    assert local_ts.astimezone(dt.UTC) == utc_ts
    assert statement.is_balanced()


@pytest.mark.parametrize("reverse", [False, True], ids=["oldest-first", "newest-first"])
def test_statement_is_balanced_tie_with_ambiguous_balance_pairs(*, reverse: bool) -> None:
    """Use summary anchors when running balances fit either tied order."""
    ts = dt.datetime(2026, 12, 1, 12, 0, tzinfo=KYIV_TZ)
    transactions = (_make_tx(ts, -10, 90), _make_tx(ts, 10, 100))
    ordered = tuple(reversed(transactions)) if reverse else transactions
    statement = Statement(
        transactions=ordered,
        summary=_make_summary(opening_balance=100, closing_balance=100),
    )

    assert not is_oldest_first(ordered)
    assert statement.is_balanced()


@pytest.mark.parametrize(
    ("opening_balance", "closing_balance"),
    [(120, 100), (120, None), (None, 100)],
    ids=["both-anchors", "opening-only", "closing-only"],
)
@pytest.mark.parametrize("reverse", [False, True], ids=["oldest-first", "newest-first"])
def test_statement_rejects_wrong_anchors_in_both_tied_orders(
    opening_balance: int | None, closing_balance: int | None, *, reverse: bool
) -> None:
    """Reject summary anchors that do not match either tied order."""
    ts = dt.datetime(2026, 12, 1, 12, 0, tzinfo=KYIV_TZ)
    transactions = (_make_tx(ts, -10, 90), _make_tx(ts, -10, None))
    statement = Statement(
        transactions=tuple(reversed(transactions)) if reverse else transactions,
        summary=_make_summary(opening_balance=opening_balance, closing_balance=closing_balance),
    )

    assert not statement.is_balanced()


@pytest.mark.parametrize(
    ("first_balance", "expected"),
    [(90, True), (80, False)],
    ids=["matches-utc-order", "matches-reverse-only"],
)
@pytest.mark.parametrize("reverse", [False, True], ids=["oldest-first", "newest-first"])
def test_statement_compares_dst_fold_endpoints_in_utc(
    first_balance: int, *, expected: bool, reverse: bool
) -> None:
    """Do not try the reverse order when equal wall times have different UTC times."""
    earlier = dt.datetime(2026, 10, 25, 3, 30, tzinfo=KYIV_TZ, fold=0)
    later = dt.datetime(2026, 10, 25, 3, 30, tzinfo=KYIV_TZ, fold=1)
    transactions = (_make_tx(earlier, -10, first_balance), _make_tx(later, -10, None))
    statement = Statement(
        transactions=tuple(reversed(transactions)) if reverse else transactions,
        summary=_make_summary(opening_balance=100, closing_balance=80),
    )

    assert earlier == later
    assert earlier.astimezone(dt.UTC) < later.astimezone(dt.UTC)
    assert statement.is_balanced() is expected


@pytest.mark.parametrize(
    ("oldest_balance", "expected_opening"),
    [("100.00", 11000), ("-", None)],
    ids=["both-anchors", "closing-only"],
)
def test_statement_rejects_inconsistent_csv_rows_with_derived_anchors(
    oldest_balance: str, expected_opening: int | None
) -> None:
    """Reject broken running balances when CSV provides derived summary anchors."""
    csv_header = (
        '"Дата i час операції","Деталі операції",MCC,"Сума в валюті картки (UAH)",'
        '"Сума в валюті операції",Валюта,Курс,"Сума комісій (UAH)",'
        '"Сума кешбеку (UAH)","Залишок після операції"\n'
    )
    csv_text = (
        csv_header
        + '"14.12.2026 09:47:37",NEWEST,5411,-10.0,-10.0,UAH,—,—,—,80.00\n'
        + '"14.12.2026 09:47:37",BROKEN,5411,-10.0,-10.0,UAH,—,—,—,999.00\n'
        + f'"14.12.2026 09:47:37",OLDEST,5411,-10.0,-10.0,UAH,—,—,—,{oldest_balance}\n'
    )
    statement = parse_statement_csv_text(csv_text)

    assert statement.summary is not None
    assert statement.summary.opening_balance == expected_opening
    assert statement.summary.closing_balance == 8000
    assert statement.computed_expenses == 3000
    assert not statement.is_balanced()


def test_statement_is_balanced_without_row_balances_requires_summary_anchors() -> None:
    """Require both opening and closing summary balances when rows have no balances."""
    ts = dt.datetime(2026, 12, 1, 12, 0, tzinfo=KYIV_TZ)
    txs = (_make_tx(ts, -10, None), _make_tx(ts, -20, None))

    no_anchors = Statement(transactions=txs, summary=_make_summary())
    opening_only = Statement(transactions=txs, summary=_make_summary(opening_balance=100))
    closing_only = Statement(transactions=txs, summary=_make_summary(closing_balance=70))
    both_anchors_match = Statement(
        transactions=txs,
        summary=_make_summary(opening_balance=100, closing_balance=70),
    )
    both_anchors_mismatch = Statement(
        transactions=txs,
        summary=_make_summary(opening_balance=100, closing_balance=60),
    )

    assert not no_anchors.is_balanced()
    assert not opening_only.is_balanced()
    assert not closing_only.is_balanced()
    assert both_anchors_match.is_balanced()
    assert not both_anchors_mismatch.is_balanced()


def test_statement_is_balanced_returns_true_when_summary_is_none() -> None:
    """Return True when the statement has no summary."""
    ts = dt.datetime(2026, 12, 1, 12, 0, tzinfo=KYIV_TZ)
    statement = Statement(transactions=(_make_tx(ts, -10, None),), summary=None)

    assert statement.is_balanced()
