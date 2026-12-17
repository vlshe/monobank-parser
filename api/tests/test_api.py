"""Verify the Monobank HTTP API with synthetic statements."""

from __future__ import annotations

import asyncio
import signal
import sys
import time
import warnings
from datetime import date, datetime
from decimal import InvalidOperation
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from typing import TYPE_CHECKING, Any
from unittest.mock import Mock

import pytest
from httpx import ASGITransport, AsyncClient
from openpyxl import Workbook

from api import main as api_main
from api import monobank as monobank_api
from api.errors import StatementError
from api.main import MAX_PAYLOAD_BYTES, app
from api.monobank import parse_monobank
from monobank_parser import Statement, StatementSummary, Transaction, parse_statement_xls_bytes
from monobank_parser._common import KYIV_TZ

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable

pytestmark = pytest.mark.anyio
MONOBANK_URL = "/v1/monobank/parse"
SYNTHETIC_IBAN = "UA" + "0" * 27

SAMPLE_CSV = (
    '"Дата i час операції","Деталі операції",MCC,"Сума в валюті картки (UAH)",'
    '"Сума в валюті операції",Валюта,Курс,"Сума комісій (UAH)",'
    '"Сума кешбеку (UAH)","Залишок після операції"\n'
    '"14.12.2026 09:47:37",DEMO RIDE,4121,-92.0,-92.0,UAH,—,—,0.69,1408.00\n'
    '"10.12.2026 10:00:00",DEMO STORE,5411,-500.0,-10.0,EUR,50.0,—,—,1500.00\n'
    '"01.12.2026 08:00:00",DEMO DEPOSIT,4829,2000.0,2000.0,UAH,—,—,—,2000.00\n'
).encode()


@pytest.fixture
def anyio_backend() -> str:
    """Run HTTP tests with the asyncio backend."""
    return "asyncio"


@pytest.fixture
async def client() -> AsyncIterator[AsyncClient]:
    """Provide a test client for one test."""
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://testserver"
    ) as test_client:
        yield test_client


def _build_monobank_xls(
    *,
    closing_balance: str = "1 408.00 UAH",
    rows: list[list[object]] | None = None,
) -> bytes:
    wb = Workbook()
    ws = wb.worksheets[0]
    ws.append([f"Рахунок: {SYNTHETIC_IBAN}"])
    ws.append(["Період: 01.12.2026 \u2013 15.12.2026"])
    ws.append(["Баланс на початок періоду: 1 000.00 UAH"])
    ws.append([f"Баланс на кінець періоду: {closing_balance}"])
    ws.append(
        [
            "Дата i час операції",
            "Деталі операції",
            "MCC",
            "Сума в валюті картки (UAH)",
            "Сума в валюті операції",
            "Валюта",
            "Курс",
            "Сума комісій (UAH)",
            "Сума кешбеку (UAH)",
            "Залишок після операції",
        ]
    )
    default_rows: list[list[object]] = [
        ["14.12.2026 09:47:37", "DEMO SHOP", "5411", -92.0, -92.0, "UAH", "—", "—", 0.69, 1408.0],
        ["02.12.2026 10:00:00", "DEMO INCOME", "4829", 500.0, 500.0, "UAH", "—", "—", "—", 1500.0],
    ]
    for row in rows if rows is not None else default_rows:
        ws.append(row)
    with BytesIO() as buf:
        wb.save(buf)
        wb.close()
        return buf.getvalue()


async def test_healthz(client: AsyncClient) -> None:
    """Return the status of the API."""
    response = await client.get("/healthz")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


# --- Monobank tests ---


async def test_parse_monobank_xls(client: AsyncClient) -> None:
    """Parse a synthetic Monobank OOXML .xls statement."""
    body = _build_monobank_xls()

    response = await client.post(
        f"{MONOBANK_URL}?format=xls",
        content=body,
        headers={"Content-Type": "application/octet-stream"},
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["content_sha256"] == sha256(body).hexdigest()
    assert payload["skipped_zero_amount"] == 0
    assert payload["summary"] == {
        "account_iban": SYNTHETIC_IBAN,
        "currency": "UAH",
        "period_start": "2026-12-01",
        "period_end": "2026-12-15",
        "opening_balance": 100000,
        "closing_balance": 140800,
    }
    assert len(payload["transactions"]) == 2
    assert payload["transactions"][0]["amount_minor"] == -9200
    assert payload["transactions"][0]["external_id"].startswith("mono:")


async def test_parse_monobank_csv(client: AsyncClient) -> None:
    """Parse a synthetic Monobank CSV statement with foreign currency."""
    response = await client.post(f"{MONOBANK_URL}?format=csv", content=SAMPLE_CSV)

    assert response.status_code == 200
    payload = response.json()
    assert payload["skipped_zero_amount"] == 0
    assert payload["summary"]["account_iban"] is None
    assert payload["summary"]["currency"] == "UAH"
    assert len(payload["transactions"]) == 3
    assert payload["transactions"][1]["original_currency"] == "EUR"
    assert payload["transactions"][1]["original_amount_minor"] == -1000


async def test_monobank_drops_zero_amount_after_balance_check(client: AsyncClient) -> None:
    """Validate balance first, then drop zero-amount rows and report skipped_zero_amount."""
    body = _build_monobank_xls(
        closing_balance="1 500.00 UAH",
        rows=[
            ["14.12.2026 09:47:37", "DEMO ZERO", "5411", 0.0, 0.0, "UAH", "—", "—", "—", 1500.0],
            [
                "02.12.2026 10:00:00",
                "DEMO INCOME",
                "4829",
                500.0,
                500.0,
                "UAH",
                "—",
                "—",
                "—",
                1500.0,
            ],
        ],
    )

    response = await client.post(f"{MONOBANK_URL}?format=xls", content=body)

    assert response.status_code == 200
    payload = response.json()
    assert payload["skipped_zero_amount"] == 1
    assert len(payload["transactions"]) == 1
    assert payload["transactions"][0]["amount_minor"] == 50000


def test_monobank_deterministic_external_id_suffix_and_missing_balance(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Append occurrence suffix for duplicate keys and hash fallback when balance is missing."""
    ts = datetime(2026, 12, 14, 9, 47, 37, tzinfo=KYIV_TZ)
    tx_dup = Transaction(
        date=date(2026, 12, 14),
        operation_at=ts,
        details="DUP",
        mcc=5411,
        amount=-1000,
        balance=None,
    )
    tx_same_bal = Transaction(
        date=date(2026, 12, 14),
        operation_at=ts,
        details="SAME",
        mcc=5411,
        amount=2000,
        balance=10000,
    )
    summary = StatementSummary(
        account_iban=SYNTHETIC_IBAN,
        currency="UAH",
        period_start=date(2026, 12, 1),
        period_end=date(2026, 12, 15),
        opening_balance=10000,
        closing_balance=10000,
    )
    statement = Mock(spec=Statement, summary=summary, transactions=(tx_dup, tx_dup, tx_same_bal))
    monkeypatch.setattr(monobank_api, "parse_statement_xls_bytes", lambda _raw: statement)

    result = parse_monobank(bytearray(b"PK"), "xls")

    transactions: Any = result["transactions"]
    ext_ids = [row["external_id"] for row in transactions]
    assert all(isinstance(eid, str) and eid.startswith("mono:") for eid in ext_ids)
    assert ext_ids[1] == f"{ext_ids[0]}:2"
    assert ext_ids[2] == f"mono:{int(ts.timestamp())}:2000:10000"


@pytest.mark.parametrize(
    ("file_format", "body"),
    [
        ("xls", b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1legacy"),
        ("xlsx", b"%PDF other format"),
        ("pdf", b"PK other format"),
        ("pdf", b""),
        ("csv", b"PK zip data"),
        ("csv", b""),
    ],
)
async def test_monobank_rejects_bad_magic(
    client: AsyncClient, file_format: str, body: bytes
) -> None:
    """Reject a body that does not match the expected file signature."""
    response = await client.post(MONOBANK_URL, params={"format": file_format}, content=body)

    assert response.status_code == 422
    assert response.json() == {"error": "invalid_magic_bytes"}


@pytest.mark.parametrize("params", [{"format": "ofx"}, {"format": "json"}, {}])
async def test_monobank_rejects_unsupported_format(
    client: AsyncClient, params: dict[str, str]
) -> None:
    """Reject missing or unsupported file formats."""
    response = await client.post(MONOBANK_URL, params=params, content=b"PK")

    assert response.status_code == 422
    assert response.json() == {"error": "unsupported_format"}


async def test_monobank_accepts_csv_with_same_second_rows(client: AsyncClient) -> None:
    """Accept and preserve the source order of tied CSV rows."""
    text = (
        '"Дата i час операції","Деталі операції",MCC,"Сума в валюті картки (UAH)",'
        '"Сума в валюті операції",Валюта,Курс,"Сума комісій (UAH)",'
        '"Сума кешбеку (UAH)","Залишок після операції"\n'
        '"14.12.2026 12:00:00",NEW,5411,-1,-1,UAH,—,—,—,93\n'
        '"14.12.2026 11:00:00",FIRST,5411,-3,-3,UAH,—,—,—,96\n'
        '"14.12.2026 11:00:00",SECOND,5411,-2,-2,UAH,—,—,—,94\n'
        '"14.12.2026 10:00:00",OLD,5411,-1,-1,UAH,—,—,—,99\n'
    )
    response = await client.post(f"{MONOBANK_URL}?format=csv", content=text.encode())
    assert response.status_code == 200
    assert [tx["description"] for tx in response.json()["transactions"]] == [
        "NEW",
        "FIRST",
        "SECOND",
        "OLD",
    ]


async def test_monobank_accepts_statement_with_balance_jump(client: AsyncClient) -> None:
    """Accept statements whose header balances jump (for example, credit limit changes)."""
    body = _build_monobank_xls(closing_balance="9 999.00 UAH")

    response = await client.post(f"{MONOBANK_URL}?format=xls", content=body)

    assert response.status_code == 200
    payload = response.json()
    assert payload["summary"]["closing_balance"] == 999900
    assert len(payload["transactions"]) == 2


@pytest.mark.parametrize(
    "exception_type", [ValueError, TypeError, OSError, RuntimeError, InvalidOperation]
)
def test_monobank_parser_errors_do_not_expose_statement_data(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    exception_type: type[Exception],
) -> None:
    """Hide parser exception messages and map ArithmeticError to 422 parse_error."""
    sensitive_detail = f"synthetic private data {SYNTHETIC_IBAN}"

    def fail_parsing(_raw: bytes) -> Statement:
        raise exception_type(sensitive_detail)

    monkeypatch.setattr(monobank_api, "parse_statement_xls_bytes", fail_parsing)

    with pytest.raises(StatementError) as raised:
        parse_monobank(bytearray(b"PK"), "xls")

    assert raised.value.code == "parse_error"
    assert raised.value.detail == "Unable to parse the statement."
    assert sensitive_detail not in caplog.text
    assert sensitive_detail not in str(raised.value)


def test_monobank_suppresses_warnings(monkeypatch: pytest.MonkeyPatch) -> None:
    """Suppress openpyxl and parser warnings so raw cell values never leak."""

    def warn_then_parse(raw: bytes) -> Statement:
        warnings.warn("PRIVATE CELL VALUE", UserWarning, stacklevel=1)
        return parse_statement_xls_bytes(raw)

    monkeypatch.setattr(monobank_api, "parse_statement_xls_bytes", warn_then_parse)

    with warnings.catch_warnings(record=True) as recorded:
        warnings.simplefilter("always")
        result = parse_monobank(bytearray(_build_monobank_xls()), "xls")

    assert result["summary"]
    assert recorded == []


async def test_monobank_rejects_oversized_payload_without_content_length(
    client: AsyncClient,
) -> None:
    """Reject streamed bodies larger than 10 MiB."""

    async def body() -> AsyncIterator[bytes]:
        yield b"PK"
        for _ in range(10):
            yield b"\0" * (1024 * 1024)

    response = await client.post(f"{MONOBANK_URL}?format=xls", content=body())

    assert response.status_code == 413
    assert response.json() == {"error": "payload_too_large"}


async def test_rejects_early_on_content_length_header(client: AsyncClient) -> None:
    """Reject oversized Content-Length before reading any request body bytes."""
    read_started = False

    async def body() -> AsyncIterator[bytes]:
        nonlocal read_started
        read_started = True
        yield b"PK"

    response = await client.post(
        f"{MONOBANK_URL}?format=xls",
        content=body(),
        headers={"Content-Length": str(MAX_PAYLOAD_BYTES + 1)},
    )

    assert response.status_code == 413
    assert response.json() == {"error": "payload_too_large"}
    assert not read_started


async def test_admission_limiter_acquired_before_body_buffering(
    client: AsyncClient,
) -> None:
    """Wait on parse_limiter before buffering the incoming request body."""
    body_read_started = asyncio.Event()

    async def body() -> AsyncIterator[bytes]:
        body_read_started.set()
        yield b"PK"

    await api_main.parse_limiter.acquire()
    try:
        req_task = asyncio.create_task(client.post(f"{MONOBANK_URL}?format=xls", content=body()))
        await asyncio.sleep(0.05)
        assert not body_read_started.is_set()
    finally:
        api_main.parse_limiter.release()

    response = await req_task
    assert body_read_started.is_set()
    assert response.status_code == 422


# --- Worker isolation, deadlines, and cleanup ---

type WorkerLauncher = Callable[..., Awaitable[asyncio.subprocess.Process]]

BLOCKING_WORKER = "import time; time.sleep(600)"
TERM_IGNORING_WORKER = (
    "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(600)"
)


class WorkerLog:
    """Record the worker processes and temp directories started during a test."""

    def __init__(self) -> None:
        """Start with empty records."""
        self.procs: list[asyncio.subprocess.Process] = []
        self.tmp_dirs: list[Path] = []
        self.returncodes_at_start: list[list[int | None]] = []


def _substitute_worker(monkeypatch: pytest.MonkeyPatch, script: str | None) -> WorkerLog:
    """Run the given script instead of the worker module, or the real worker when None."""
    log = WorkerLog()
    real_launch: WorkerLauncher = asyncio.create_subprocess_exec

    async def launch(
        *args: str, env: dict[str, str], **kwargs: int | Path
    ) -> asyncio.subprocess.Process:
        log.returncodes_at_start.append([proc.returncode for proc in log.procs])
        command = args if script is None else (sys.executable, "-c", script)
        proc = await real_launch(*command, env=env, **kwargs)
        log.procs.append(proc)
        log.tmp_dirs.append(Path(env["TMPDIR"]))
        return proc

    monkeypatch.setattr(asyncio, "create_subprocess_exec", launch)
    return log


def _assert_clean(log: WorkerLog) -> None:
    assert api_main.parse_limiter.total_tokens == 1
    assert log.procs
    assert all(proc.returncode is not None for proc in log.procs)
    assert not any(path.exists() for path in log.tmp_dirs)
    assert api_main.parse_limiter.borrowed_tokens == 0


async def test_worker_success_reaps_child_and_removes_temp_dir(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Parse through the real worker for CSV and XLS uploads and clean up afterwards."""
    log = _substitute_worker(monkeypatch, None)
    xls_body = _build_monobank_xls()

    csv_response = await client.post(f"{MONOBANK_URL}?format=csv", content=SAMPLE_CSV)
    xls_response = await client.post(f"{MONOBANK_URL}?format=xls", content=xls_body)

    assert csv_response.status_code == 200
    assert csv_response.json()["content_sha256"] == sha256(SAMPLE_CSV).hexdigest()
    assert xls_response.status_code == 200
    assert xls_response.json()["content_sha256"] == sha256(xls_body).hexdigest()
    assert len(log.procs) == 2
    _assert_clean(log)


async def test_monobank_malformed_body_returns_422_without_logging_data(
    client: AsyncClient, capfd: pytest.CaptureFixture[str]
) -> None:
    """Return parse_error for a malformed upload and keep its bytes out of output."""
    marker = b"PRIVATE-MARKER-0001"

    response = await client.post(f"{MONOBANK_URL}?format=xls", content=b"PK" + marker)

    assert response.status_code == 422
    assert response.json() == {
        "error": "parse_error",
        "detail": "Unable to parse the statement.",
    }
    captured = capfd.readouterr()
    assert marker.decode() not in captured.out + captured.err
    assert captured == ("", "")


async def test_stalled_upload_returns_408_and_releases_limiter(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Return 408 when the client stops sending and free the limiter."""
    monkeypatch.setattr(api_main, "BODY_READ_TIMEOUT_SECONDS", 0.2)

    async def body() -> AsyncIterator[bytes]:
        yield b"PK"
        await asyncio.sleep(5)
        yield b"PK"

    response = await client.post(f"{MONOBANK_URL}?format=xls", content=body())

    assert response.status_code == 408
    assert response.json() == {"error": "request_timeout"}
    assert api_main.parse_limiter.borrowed_tokens == 0


async def test_trickled_upload_returns_408_at_total_deadline(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Return 408 when each chunk is quick but the total read exceeds the deadline."""
    monkeypatch.setattr(api_main, "BODY_READ_TIMEOUT_SECONDS", 0.3)

    async def body() -> AsyncIterator[bytes]:
        yield b"PK"
        for _ in range(200):
            await asyncio.sleep(0.05)
            yield b"\0"

    response = await client.post(f"{MONOBANK_URL}?format=xls", content=body())

    assert response.status_code == 408
    assert response.json() == {"error": "request_timeout"}
    assert api_main.parse_limiter.borrowed_tokens == 0


@pytest.mark.parametrize("script", [BLOCKING_WORKER, TERM_IGNORING_WORKER])
async def test_parse_timeout_returns_504_and_kills_child(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch, script: str
) -> None:
    """Return 504, kill the blocked child, reap it, and delete the temp dir."""
    monkeypatch.setattr(api_main, "PARSE_TIMEOUT_SECONDS", 0.5)
    monkeypatch.setattr(api_main, "WORKER_KILL_GRACE_SECONDS", 0.3)
    log = _substitute_worker(monkeypatch, script)

    response = await asyncio.wait_for(
        client.post(f"{MONOBANK_URL}?format=xls", content=b"PK"), timeout=5
    )

    assert response.status_code == 504
    assert response.json() == {"error": "parse_timeout"}
    assert len(log.procs) == 1
    _assert_clean(log)


async def test_blocked_child_is_reaped_before_next_upload_starts(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Start the next worker only after the previous child has exited."""
    monkeypatch.setattr(api_main, "PARSE_TIMEOUT_SECONDS", 0.5)
    log = _substitute_worker(monkeypatch, BLOCKING_WORKER)

    first = asyncio.create_task(client.post(f"{MONOBANK_URL}?format=xls", content=b"PK"))
    await asyncio.sleep(0.1)
    second = asyncio.create_task(client.post(f"{MONOBANK_URL}?format=xlsx", content=b"PK"))
    responses = await asyncio.gather(first, second)

    assert [r.status_code for r in responses] == [504, 504]
    assert log.returncodes_at_start[1] != [None]
    assert log.returncodes_at_start[1][0] is not None
    _assert_clean(log)


async def test_cancelled_request_reaps_child_and_cleans_up(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Reap the child and clean up when the request is cancelled."""
    log = _substitute_worker(monkeypatch, BLOCKING_WORKER)

    task = asyncio.create_task(client.post(f"{MONOBANK_URL}?format=xls", content=b"PK"))
    for _ in range(100):
        if log.procs:
            break
        await asyncio.sleep(0.05)
    await asyncio.sleep(0.1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    _assert_clean(log)


@pytest.mark.parametrize(
    "script",
    [
        "import sys; sys.exit(4)",
        "print('not json')",
        "print('[1]')",
        "print('{}')",
        'print(\'{"ok": 1, "result": {}}\')',
        "print('{\"ok\": 0}')",
        "print('{\"ok\": [1]}')",
        'print(\'{"ok": {"a": 1}}\')',
    ],
)
async def test_worker_crash_or_invalid_envelope_returns_generic_500(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch, script: str
) -> None:
    """Return a generic 500 for a crashed worker or an invalid envelope."""
    log = _substitute_worker(monkeypatch, script)

    response = await client.post(f"{MONOBANK_URL}?format=xls", content=b"PK")

    assert response.status_code == 500
    assert response.json() == {"error": "internal_error"}
    _assert_clean(log)


async def test_worker_output_limit_exit_returns_422(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Map the worker output limit exit code to its statement error."""
    log = _substitute_worker(monkeypatch, "import sys; sys.exit(3)")
    response = await asyncio.wait_for(
        client.post(f"{MONOBANK_URL}?format=xls", content=b"PK"), timeout=5
    )
    assert response.status_code == 422
    assert response.json() == {"error": "output_too_large"}
    _assert_clean(log)


async def test_worker_statement_error_envelope_maps_to_422(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Map an error envelope to the existing 422 response shape."""
    script = "import json; print(json.dumps({'ok': False, 'code': 'parse_error', 'detail': 'x'}))"
    _substitute_worker(monkeypatch, script)

    response = await client.post(f"{MONOBANK_URL}?format=xls", content=b"PK")

    assert response.status_code == 422
    assert response.json() == {"error": "parse_error", "detail": "x"}


async def test_worker_exit_race_does_not_turn_result_into_500(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ignore a signal sent to a worker that already exited."""
    monkeypatch.setattr(api_main, "PARSE_TIMEOUT_SECONDS", 0.3)
    log = _substitute_worker(monkeypatch, BLOCKING_WORKER)
    real_send_signal = asyncio.subprocess.Process.send_signal

    def racing_send_signal(self: asyncio.subprocess.Process, _sig: int) -> None:
        real_send_signal(self, signal.SIGKILL)
        raise ProcessLookupError

    monkeypatch.setattr(asyncio.subprocess.Process, "send_signal", racing_send_signal)

    response = await client.post(f"{MONOBANK_URL}?format=xls", content=b"PK")

    assert response.status_code == 504
    _assert_clean(log)


async def test_cancel_during_grace_period_still_kills_and_reaps_child(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Keep the limiter and temp dir until a SIGTERM-ignoring child is killed and reaped."""
    monkeypatch.setattr(api_main, "WORKER_KILL_GRACE_SECONDS", 0.5)
    log = _substitute_worker(monkeypatch, TERM_IGNORING_WORKER)

    task = asyncio.create_task(client.post(f"{MONOBANK_URL}?format=xls", content=b"PK"))
    for _ in range(100):
        if log.procs:
            break
        await asyncio.sleep(0.05)
    await asyncio.sleep(0.3)
    task.cancel()
    await asyncio.sleep(0.1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert api_main.parse_limiter.borrowed_tokens == 1
    assert log.tmp_dirs[0].exists()

    for _ in range(100):
        if log.procs[0].returncode is not None and api_main.parse_limiter.borrowed_tokens == 0:
            break
        await asyncio.sleep(0.05)

    _assert_clean(log)


async def test_large_output_at_deadline_does_not_hold_limiter(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Drain a paused stdout pipe so the worker is reaped and the limiter is released."""
    monkeypatch.setattr(api_main, "PARSE_TIMEOUT_SECONDS", 0.5)
    script = (
        "import os, signal, sys, time\n"
        "signal.signal(signal.SIGTERM, lambda *_: None)\n"
        "time.sleep(0.3)\n"
        "os.write(1, b'x' * (8 * 1024 * 1024))\n"
    )
    monkeypatch.setattr(api_main, "WORKER_KILL_GRACE_SECONDS", 3.0)
    log = _substitute_worker(monkeypatch, script)

    response = await asyncio.wait_for(
        client.post(f"{MONOBANK_URL}?format=xls", content=b"PK"), timeout=15
    )

    assert response.status_code in {500, 504}
    _assert_clean(log)


async def test_chunked_ber_with_many_empty_chunks_is_rejected_quickly(
    client: AsyncClient,
) -> None:
    """Reject a CMS-like body with millions of empty chunks without blocking the event loop."""
    body = b"\x30\x80" + b"\x04\x00" * (MAX_PAYLOAD_BYTES // 2 - 4)

    started = time.monotonic()
    health = asyncio.create_task(client.get("/healthz"))
    response = await client.post(f"{MONOBANK_URL}?format=pdf", content=body)

    assert response.status_code == 422
    assert response.json() == {"error": "invalid_magic_bytes"}
    assert (await health).status_code == 200
    assert time.monotonic() - started < 30
