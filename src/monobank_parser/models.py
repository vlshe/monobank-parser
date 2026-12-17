"""Domain models for parsed Monobank account statements."""

import datetime as dt
import itertools
from bisect import bisect_left
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

__all__ = [
    "Currency",
    "OutputFormat",
    "Statement",
    "StatementSummary",
    "Transaction",
    "is_oldest_first",
]

_MIN_PAIR_LENGTH = 2
_MAX_MISSING_BALANCE_GROUP = 6

type Currency = Literal["UAH", "USD", "EUR", "PLN"]
type OutputFormat = Literal["json", "csv"]


@dataclass(frozen=True, slots=True)
class Transaction:
    """Single transaction entry from a Monobank statement."""

    date: dt.date
    operation_at: dt.datetime
    details: str
    mcc: int | None
    amount: int
    currency: Currency = "UAH"
    original_amount: int | None = None
    original_currency: str | None = None
    exchange_rate: str | None = None
    commission: int = 0
    cashback: int = 0
    balance: int | None = None

    def to_dict(self) -> dict[str, str | int | None]:
        """Serialize the transaction to a JSON-ready dictionary."""
        return {
            "date": self.date.isoformat(),
            "operation_at": self.operation_at.isoformat(),
            "details": self.details,
            "mcc": self.mcc,
            "amount": self.amount,
            "currency": self.currency,
            "original_amount": self.original_amount,
            "original_currency": self.original_currency,
            "exchange_rate": self.exchange_rate,
            "commission": self.commission,
            "cashback": self.cashback,
            "balance": self.balance,
        }


@dataclass(frozen=True, slots=True)
class StatementSummary:
    """Non-PII metadata and balance totals from a Monobank statement."""

    account_iban: str | None
    currency: Currency
    period_start: dt.date
    period_end: dt.date
    generated_at: dt.date | None = None
    opening_balance: int | None = None
    closing_balance: int | None = None
    credit_limit: int | None = None
    debt: int | None = None
    total_expenses: int | None = None
    total_income: int | None = None

    def to_dict(self) -> dict[str, str | int | None]:
        """Serialize the statement summary to a JSON-ready dictionary."""
        return {
            "account_iban": self.account_iban,
            "currency": self.currency,
            "period_start": self.period_start.isoformat(),
            "period_end": self.period_end.isoformat(),
            "generated_at": self.generated_at.isoformat() if self.generated_at else None,
            "opening_balance": self.opening_balance,
            "closing_balance": self.closing_balance,
            "credit_limit": self.credit_limit,
            "debt": self.debt,
            "total_expenses": self.total_expenses,
            "total_income": self.total_income,
        }


@dataclass(frozen=True, slots=True)
class Statement:
    """Parsed Monobank statement with transactions and optional summary."""

    transactions: tuple[Transaction, ...]
    summary: StatementSummary | None = None

    @property
    def computed_income(self) -> int:
        """Return total credited amount in minor units across all transactions."""
        return sum(t.amount for t in self.transactions if t.amount > 0)

    @property
    def computed_expenses(self) -> int:
        """Return total debited magnitude in minor units across all transactions."""
        return sum(-t.amount for t in self.transactions if t.amount < 0)

    def is_balanced(self) -> bool:
        """Return whether parsed transactions reconcile against header totals."""
        if self.summary is None:
            return True
        if (
            self.summary.total_income is not None
            and self.computed_income != self.summary.total_income
        ):
            return False
        if (
            self.summary.total_expenses is not None
            and self.computed_expenses != self.summary.total_expenses
        ):
            return False
        if (
            self.summary.opening_balance is not None
            and self.summary.closing_balance is not None
            and (
                self.summary.opening_balance + self.computed_income - self.computed_expenses
                != self.summary.closing_balance
            )
        ):
            return False
        return self._running_balances_match()

    def _running_balances_match(self) -> bool:
        """Verify running balances in chronological order and anchor them to summary totals."""
        if not self.transactions:
            return True
        if (
            len(self.transactions) >= _MIN_PAIR_LENGTH
            and self.transactions[0].operation_at.astimezone(dt.UTC)
            == self.transactions[-1].operation_at.astimezone(dt.UTC)
            and (
                self._check_chronological_balances(tuple(reversed(self.transactions)))
                or self._check_chronological_balances(self.transactions)
            )
        ):
            return True
        ordered = (
            self.transactions
            if is_oldest_first(self.transactions)
            else tuple(reversed(self.transactions))
        )
        if self._check_chronological_balances(ordered):
            return True
        if any(
            left.operation_at.astimezone(dt.UTC) > right.operation_at.astimezone(dt.UTC)
            for left, right in itertools.pairwise(ordered)
        ):
            return False
        rearranged = _reorder_tied_balances(ordered, self.summary)
        return rearranged is not None and self._check_chronological_balances(rearranged)

    def _check_chronological_balances(self, ordered: Sequence[Transaction]) -> bool:
        """Check consecutive known balances and summary anchors for oldest-first rows."""
        known_indices = [idx for idx, tx in enumerate(ordered) if tx.balance is not None]
        if not known_indices:
            return (
                self.summary is not None
                and self.summary.opening_balance is not None
                and self.summary.closing_balance is not None
            )

        if not _consecutive_balances_match(ordered, known_indices):
            return False

        if self.summary is not None:
            first_idx = known_indices[0]
            first_balance = ordered[first_idx].balance
            if self.summary.opening_balance is not None and first_balance is not None:
                opening_delta = sum(ordered[k].amount for k in range(first_idx + 1))
                if self.summary.opening_balance + opening_delta != first_balance:
                    return False

            last_idx = known_indices[-1]
            last_balance = ordered[last_idx].balance
            if self.summary.closing_balance is not None and last_balance is not None:
                closing_delta = sum(ordered[k].amount for k in range(last_idx + 1, len(ordered)))
                if last_balance + closing_delta != self.summary.closing_balance:
                    return False

        return True


def _reorder_tied_balances(
    ordered: Sequence[Transaction], summary: StatementSummary | None
) -> tuple[Transaction, ...] | None:
    result = list(ordered)
    start = 0
    previous_balance = summary.opening_balance if summary else None
    while start < len(result):
        end = start + 1
        timestamp = result[start].operation_at.astimezone(dt.UTC)
        while end < len(result) and result[end].operation_at.astimezone(dt.UTC) == timestamp:
            end += 1
        group = result[start:end]
        if len(group) > 1 and any(tx.balance is not None for tx in group):
            sorted_group = _sort_tied_group(result, start, end, previous_balance, summary)
            if sorted_group is None:
                return None
            result[start:end] = sorted_group
        for tx in result[start:end]:
            if tx.balance is not None:
                previous_balance = tx.balance
            elif previous_balance is not None:
                previous_balance += tx.amount
        start = end
    return tuple(result)


def _sort_tied_group(
    transactions: Sequence[Transaction],
    start: int,
    end: int,
    previous_balance: int | None,
    summary: StatementSummary | None,
) -> list[Transaction] | None:
    expected = previous_balance
    if expected is None and summary is not None and summary.closing_balance is not None:
        expected = summary.closing_balance - sum(tx.amount for tx in transactions[start:])
    if expected is None:
        expected = _next_known_start(transactions, start, end)
    group = transactions[start:end]
    if all(tx.balance is not None for tx in group):
        return _balance_path(group, expected)
    return _missing_balance_path(group, expected)


def _next_known_start(transactions: Sequence[Transaction], start: int, end: int) -> int | None:
    for index in range(end, len(transactions)):
        tx = transactions[index]
        if tx.balance is None:
            continue
        timestamp = tx.operation_at.astimezone(dt.UTC)
        if (
            index + 1 < len(transactions)
            and transactions[index + 1].operation_at.astimezone(dt.UTC) == timestamp
        ) or (index > end and transactions[index - 1].operation_at.astimezone(dt.UTC) == timestamp):
            return None
        return tx.balance - sum(item.amount for item in transactions[start : index + 1])
    return None


def _missing_balance_path(
    transactions: Sequence[Transaction], start_balance: int | None
) -> list[Transaction] | None:
    if len(transactions) > _MAX_MISSING_BALANCE_GROUP:
        return list(transactions)
    for candidate in itertools.permutations(transactions):
        balance = start_balance
        for tx in candidate:
            if balance is not None:
                balance += tx.amount
            if tx.balance is not None:
                if balance is not None and balance != tx.balance:
                    break
                balance = tx.balance
        else:
            return list(candidate)
    return None


def _balance_path(
    transactions: Sequence[Transaction], start_balance: int | None
) -> list[Transaction] | None:
    raw_edges: list[tuple[int, int, Transaction]] = []
    for tx in transactions:
        if tx.balance is None:
            return None
        raw_edges.append((tx.balance - tx.amount, tx.balance, tx))
    vertices = [
        key
        for key, _ in itertools.groupby(
            sorted(value for source, target, _ in raw_edges for value in (source, target))
        )
    ]
    edges: list[list[tuple[int, Transaction]]] = [[] for _ in vertices]
    degrees = [0] * len(vertices)
    for source, target, tx in raw_edges:
        source_id = bisect_left(vertices, source)
        target_id = bisect_left(vertices, target)
        edges[source_id].append((target_id, tx))
        degrees[source_id] += 1
        degrees[target_id] -= 1
    starts = [index for index, degree in enumerate(degrees) if degree == 1]
    ends = [index for index, degree in enumerate(degrees) if degree == -1]
    if any(abs(degree) > 1 for degree in degrees) or len(starts) != len(ends):
        return None
    if len(starts) > 1:
        return None
    if start_balance is None:
        start_id = (
            starts[0] if starts else next(index for index, group in enumerate(edges) if group)
        )
    else:
        start_id = bisect_left(vertices, start_balance)
        if start_id == len(vertices) or vertices[start_id] != start_balance:
            return None
    if starts and starts[0] != start_id:
        return None
    return _walk_balance_path(edges, start_id, len(transactions))


def _walk_balance_path(
    edges: list[list[tuple[int, Transaction]]], start_id: int, count: int
) -> list[Transaction] | None:
    stack: list[tuple[int, Transaction | None]] = [(start_id, None)]
    path: list[Transaction] = []
    while stack:
        vertex = stack[-1][0]
        if edges[vertex]:
            next_vertex, tx = edges[vertex].pop()
            stack.append((next_vertex, tx))
        else:
            _, completed_tx = stack.pop()
            if completed_tx is not None:
                path.append(completed_tx)
    if len(path) != count:
        return None
    path.reverse()
    return path


def _consecutive_balances_match(
    ordered: Sequence[Transaction],
    known_indices: Sequence[int],
) -> bool:
    """Return whether every consecutive pair of known balances reconciles."""
    for prev_idx, curr_idx in itertools.pairwise(known_indices):
        prev_balance = ordered[prev_idx].balance
        curr_balance = ordered[curr_idx].balance
        if prev_balance is None or curr_balance is None:
            continue
        delta = sum(ordered[k].amount for k in range(prev_idx + 1, curr_idx + 1))
        if prev_balance + delta != curr_balance:
            return False
    return True


def _has_consistent_running_balances(ordered: Sequence[Transaction]) -> bool:
    """Return whether ordered rows have at least one consistent balance pair."""
    known_indices = [idx for idx, tx in enumerate(ordered) if tx.balance is not None]
    return len(known_indices) >= _MIN_PAIR_LENGTH and _consecutive_balances_match(
        ordered, known_indices
    )


def balance_order_is_oldest_first(transactions: Sequence[Transaction]) -> bool | None:
    """Return the order that the running balances alone prove, or None without a single proof."""
    forward_ok = _has_consistent_running_balances(transactions)
    reverse_ok = _has_consistent_running_balances(tuple(reversed(transactions)))
    if forward_ok == reverse_ok:
        return None
    return forward_ok


def is_oldest_first(transactions: Sequence[Transaction]) -> bool:
    """Return whether transactions are ordered oldest-first.

    On a UTC tie of the first and last row, the order is oldest-first only when the
    running balances reconcile in that order alone. Otherwise it is newest-first.
    """
    if len(transactions) < _MIN_PAIR_LENGTH:
        return False
    first_ts = transactions[0].operation_at.astimezone(dt.UTC)
    last_ts = transactions[-1].operation_at.astimezone(dt.UTC)
    if first_ts != last_ts:
        return first_ts < last_ts
    return balance_order_is_oldest_first(transactions) is True
