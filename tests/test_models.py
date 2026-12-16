"""Test statement domain models, ordering rules, and balance verification."""

import datetime as dt
from zoneinfo import ZoneInfo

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


def test_statement_is_balanced_timestamp_ties() -> None:
    """On a timestamp tie, check only the order that is_oldest_first selects."""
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
