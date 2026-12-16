"""Tests for shared parser helpers."""

import itertools
import time
from collections.abc import Sequence
from dataclasses import replace
from datetime import UTC, datetime

import pytest

from monobank_parser._common import (
    KYIV_TZ,
    is_transaction_candidate,
    resolve_dst_folds,
    resolve_statement_currency,
)
from monobank_parser.models import Currency, Transaction

FALLBACK_DAY = datetime(2024, 10, 27, 3, 0, tzinfo=KYIV_TZ)


class _Rng:
    """Deterministic linear congruential generator for reproducible random runs."""

    def __init__(self, seed: int) -> None:
        self._state = seed

    def next_int(self, low: int, high: int) -> int:
        self._state = (self._state * 6364136223846793005 + 1442695040888963407) % 2**64
        return low + (self._state >> 33) % (high - low + 1)


def _tx(operation_at: datetime) -> Transaction:
    return Transaction(
        date=operation_at.date(),
        operation_at=operation_at,
        details="x",
        mcc=None,
        amount=1,
    )


def _local(hour: int, minute: int, second: int = 0) -> datetime:
    return datetime(2024, 10, 27, hour, minute, second, tzinfo=KYIV_TZ)


def _monotonic(values: Sequence[datetime], *, oldest_first: bool) -> bool:
    return all((a <= b) if oldest_first else (a >= b) for a, b in itertools.pairwise(values))


def _reference_run(
    run: Sequence[Transaction],
    left_utc: datetime | None,
    right_utc: datetime | None,
    *,
    oldest_first: bool,
) -> list[Transaction]:
    n = len(run)
    splits = range(n + 1) if not oldest_first else range(n, -1, -1)
    for split in splits:
        candidates = []
        for idx, tx in enumerate(run):
            fold = (0 if idx < split else 1) if oldest_first else (1 if idx < split else 0)
            candidates.append(tx.operation_at.replace(fold=fold))
        bounded = [
            *([] if left_utc is None else [left_utc]),
            *(dt.astimezone(UTC) for dt in candidates),
            *([] if right_utc is None else [right_utc]),
        ]
        if _monotonic(bounded, oldest_first=oldest_first):
            return [replace(tx, operation_at=dt) for tx, dt in zip(run, candidates, strict=True)]
    return list(run)


def _is_ambiguous(value: datetime) -> bool:
    return value.replace(fold=0).utcoffset() != value.replace(fold=1).utcoffset()


def _reference(transactions: Sequence[Transaction]) -> tuple[Transaction, ...]:
    if len(transactions) < 2:
        return tuple(transactions)
    unambiguous = [
        tx.operation_at.astimezone(UTC) for tx in transactions if not _is_ambiguous(tx.operation_at)
    ]
    oldest_first = len(unambiguous) >= 2 and unambiguous[0] < unambiguous[-1]
    resolved = list(transactions)
    idx = 0
    while idx < len(resolved):
        if not _is_ambiguous(resolved[idx].operation_at):
            idx += 1
            continue
        end = idx + 1
        while end < len(resolved) and _is_ambiguous(resolved[end].operation_at):
            end += 1
        left = resolved[idx - 1].operation_at.astimezone(UTC) if idx > 0 else None
        right = resolved[end].operation_at.astimezone(UTC) if end < len(resolved) else None
        resolved[idx:end] = _reference_run(
            resolved[idx:end], left, right, oldest_first=oldest_first
        )
        idx = end
    return tuple(resolved)


def _instants(transactions: Sequence[Transaction]) -> list[datetime]:
    return [tx.operation_at.astimezone(UTC) for tx in transactions]


def _random_rows(rng: _Rng, *, oldest_first: bool, bounded: bool) -> list[Transaction]:
    size = rng.next_int(1, 9)
    minutes = [rng.next_int(0, 59) for _ in range(size)]
    rows = [_tx(_local(3, minute)) for minute in minutes]
    if bounded:
        before = _tx(datetime(2024, 10, 27, 1, rng.next_int(0, 59), tzinfo=KYIV_TZ))
        after = _tx(datetime(2024, 10, 27, 5, rng.next_int(0, 59), tzinfo=KYIV_TZ))
        rows = [before, *rows, after]
        if not oldest_first:
            rows.reverse()
    return rows


@pytest.mark.parametrize("oldest_first", [True, False])
@pytest.mark.parametrize("bounded", [True, False])
def test_resolve_dst_folds_matches_reference(*, oldest_first: bool, bounded: bool) -> None:
    """The linear algorithm gives the same result as the brute-force reference."""
    rng = _Rng(1234)
    for _ in range(600):
        rows = _random_rows(rng, oldest_first=oldest_first, bounded=bounded)
        if rng.next_int(0, 9) < 7:
            rows.sort(
                key=lambda tx: tx.operation_at.astimezone(UTC),
                reverse=not oldest_first,
            )
        actual = resolve_dst_folds(rows)
        expected = _reference(rows)
        assert actual == expected
        assert _instants(actual) == _instants(expected)


def test_resolve_dst_folds_assigns_folds_oldest_first() -> None:
    """An oldest-first run gets fold 0 first and fold 1 after the clock goes back."""
    rows = [_tx(_local(3, 10)), _tx(_local(3, 50)), _tx(_local(3, 5)), _tx(_local(3, 40))]
    rows = [_tx(_local(1, 0)), *rows, _tx(_local(5, 0))]
    result = resolve_dst_folds(rows)
    assert [tx.operation_at.fold for tx in result[1:-1]] == [0, 0, 1, 1]


def test_resolve_dst_folds_large_repeated_hour_is_linear() -> None:
    """A large repeated-hour run completes within a generous time limit."""
    rows = [_tx(_local(3, 30)) for _ in range(50_000)]
    start = time.perf_counter()
    result = resolve_dst_folds(rows)
    assert time.perf_counter() - start < 10
    assert len(result) == len(rows)


def test_resolve_dst_folds_regression_fallback_hour_then_later_row() -> None:
    """99,999 equal rows followed by one later row complete quickly."""
    rows = [_tx(_local(3, 30)) for _ in range(99_999)]
    rows.append(_tx(_local(3, 45)))
    start = time.perf_counter()
    result = resolve_dst_folds(rows)
    assert time.perf_counter() - start < 10
    assert len(result) == 100_000


def test_resolve_dst_folds_short_input_unchanged() -> None:
    """Inputs with fewer than two rows are returned as they are."""
    assert resolve_dst_folds([]) == ()
    single = _tx(_local(3, 30))
    assert resolve_dst_folds([single]) == (single,)


def test_resolve_dst_folds_unresolvable_run_matches_reference() -> None:
    """A run with no valid split matches the reference fallback."""
    rows = [
        _tx(_local(5, 0)),
        _tx(_local(3, 10)),
        _tx(_local(3, 20)),
        _tx(_local(3, 5)),
        _tx(_local(1, 0)),
        _tx(_local(4, 0)),
        _tx(_local(2, 0)),
    ]
    assert _instants(resolve_dst_folds(rows)) == _instants(_reference(rows))


def test_candidate_date_string_first_cell() -> None:
    """A date string in the first cell makes a candidate."""
    assert is_transaction_candidate(["27.10.2024 03:30:00"])
    assert is_transaction_candidate(["01.01.2024"])


def test_candidate_datetime_first_cell() -> None:
    """A datetime in the first cell makes a candidate."""
    assert is_transaction_candidate([datetime(2024, 10, 27, 3, 30, tzinfo=UTC)])


def test_candidate_bad_timestamp_with_amount() -> None:
    """A row with a card amount but no valid date is a candidate."""
    cells = ["bad", "details", "5411", "-10.00", "", "", "", "", "", "100.00"]
    assert is_transaction_candidate(cells)


@pytest.mark.parametrize("amount", ["", "-", "\u2013", "\u2014", None, "  "])
def test_candidate_rejects_empty_amount(amount: object) -> None:
    """A row without a date and with an empty or dash amount is not a candidate."""
    cells = ["", "details", "", amount, "", "", "", "", "", ""]
    assert not is_transaction_candidate(cells)


def test_candidate_rejects_short_row_without_date() -> None:
    """A short row without a date is not a candidate."""
    assert not is_transaction_candidate(["", "details", "", "-10.00"])


def test_candidate_rejects_empty_row() -> None:
    """An empty row is not a candidate."""
    assert not is_transaction_candidate([])


def test_currency_default() -> None:
    """The default currency is UAH."""
    assert resolve_statement_currency(None) == "UAH"
    assert resolve_statement_currency(None, None, None) == "UAH"


def test_currency_first_declared() -> None:
    """The first declared currency wins without an override."""
    assert resolve_statement_currency(None, None, "EUR", "USD") == "EUR"


def test_currency_override_without_declared() -> None:
    """The override is used when nothing is declared."""
    assert resolve_statement_currency("PLN") == "PLN"
    assert resolve_statement_currency("PLN", None) == "PLN"


def test_currency_override_matching_declared() -> None:
    """The override is accepted when all declared currencies match."""
    assert resolve_statement_currency("USD", "USD", None, "USD") == "USD"


@pytest.mark.parametrize("declared", [("EUR",), (None, "EUR"), ("USD", "EUR")])
def test_currency_override_conflict(declared: tuple[Currency | None, ...]) -> None:
    """The override raises when any declared currency differs."""
    with pytest.raises(ValueError, match="Currency override conflicts"):
        resolve_statement_currency("USD", *declared)
