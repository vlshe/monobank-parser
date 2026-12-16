"""Verify the unified Monobank and Kredobank HTTP API with synthetic statements."""

from __future__ import annotations

import asyncio
import time
import warnings
from datetime import date, datetime
from decimal import InvalidOperation
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from tempfile import gettempdir
from typing import TYPE_CHECKING
from unittest.mock import Mock

import pytest
from httpx import ASGITransport, AsyncClient
from kredobank_parser import Statement as KredoStatement
from kredobank_parser import StatementSummary as KredoSummary
from kredobank_parser import Transaction as KredoTransaction
from openpyxl import Workbook

from api import kredobank as kredobank_api
from api import main as api_main
from api import monobank as monobank_api
from api.main import MAX_PAYLOAD_BYTES, app
from monobank_parser import Statement, StatementSummary, Transaction, parse_statement_xls_bytes
from monobank_parser._common import KYIV_TZ

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from kredobank_parser.models import ParseMode

pytestmark = pytest.mark.anyio
MONOBANK_URL = "/v1/monobank/parse"
KREDOBANK_URL = "/v1/kredobank/parse"
SYNTHETIC_IBAN = "UA" + "0" * 27
type KredoRow = tuple[str, str, str | None, float]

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


def _kredo_card_details(currency: str, amount: str, stamp: str = "01102025 101500") -> str:
    return (
        f"Сума {amount} {currency} Дата.{stamp}, "
        "Код DEMO TERM\\DEMO ACQUIRER\\DEMO SHOP\\REF, № 0000 **** 0000"
    )


def _build_kredobank_xlsx(*rows: KredoRow, closing_balance: float = 94.5) -> bytes:
    workbook = Workbook()
    sheet = workbook.worksheets[0]
    sheet.append(("Рахунок", SYNTHETIC_IBAN))
    sheet.append(("Валюта рахунку", "UAH"))
    sheet.append(("Період", "з 01.01.2025 по 31.01.2025"))
    sheet.append(("Баланс на початок періоду", 100))
    sheet.append(("Баланс на кінець періоду", closing_balance))
    sheet.append(("Кредитний ліміт", 0))
    sheet.append(("Заборгованість", 0))
    sheet.append(("Сума витрат за період", -sum(row[3] for row in rows if row[3] < 0)))
    sheet.append(("Сума зарахувань за період", sum(row[3] for row in rows if row[3] > 0)))
    sheet.append(("Дата", "Номер документа", "Деталі операції", "Сума у валюті рахунку"))
    for row in rows:
        sheet.append(row)
    with BytesIO() as buffer:
        workbook.save(buffer)
        workbook.close()
        return buffer.getvalue()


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


async def test_monobank_deterministic_external_id_suffix_and_missing_balance(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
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
    statement.is_balanced.return_value = True
    monkeypatch.setattr(monobank_api, "parse_statement_xls_bytes", lambda _raw: statement)

    response = await client.post(f"{MONOBANK_URL}?format=xls", content=b"PK")

    assert response.status_code == 200
    ext_ids = [row["external_id"] for row in response.json()["transactions"]]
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


async def test_monobank_rejects_unbalanced_statement(client: AsyncClient) -> None:
    """Reject statements whose header balances do not reconcile."""
    body = _build_monobank_xls(closing_balance="9 999.00 UAH")

    response = await client.post(f"{MONOBANK_URL}?format=xls", content=body)

    assert response.status_code == 422
    assert response.json() == {"error": "unbalanced_statement"}


@pytest.mark.parametrize(
    "exception_type", [ValueError, TypeError, OSError, RuntimeError, InvalidOperation]
)
async def test_monobank_parser_errors_do_not_expose_statement_data(
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    exception_type: type[Exception],
) -> None:
    """Hide parser exception messages and map ArithmeticError to 422 parse_error."""
    sensitive_detail = f"synthetic private data {SYNTHETIC_IBAN}"

    def fail_parsing(_raw: bytes) -> Statement:
        raise exception_type(sensitive_detail)

    monkeypatch.setattr(monobank_api, "parse_statement_xls_bytes", fail_parsing)

    response = await client.post(f"{MONOBANK_URL}?format=xls", content=b"PK")

    assert response.status_code == 422
    assert response.json() == {
        "error": "parse_error",
        "detail": "Unable to parse the statement.",
    }
    assert sensitive_detail not in caplog.text


async def test_monobank_suppresses_warnings(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Suppress openpyxl and parser warnings so raw cell values never leak."""

    def warn_then_parse(raw: bytes) -> Statement:
        warnings.warn("PRIVATE CELL VALUE", UserWarning, stacklevel=1)
        return parse_statement_xls_bytes(raw)

    monkeypatch.setattr(monobank_api, "parse_statement_xls_bytes", warn_then_parse)

    with warnings.catch_warnings(record=True) as recorded:
        warnings.simplefilter("always")
        response = await client.post(f"{MONOBANK_URL}?format=xls", content=_build_monobank_xls())

    assert response.status_code == 200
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


async def test_parse_timeout_returns_504(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Return 504 parse_timeout when worker-thread parsing exceeds PARSE_TIMEOUT_SECONDS."""
    monkeypatch.setattr(api_main, "PARSE_TIMEOUT_SECONDS", 0.05)

    def slow_parse(_body: bytearray, _fmt: str) -> dict[str, object]:
        time.sleep(0.2)
        return {}

    monkeypatch.setattr(api_main, "parse_monobank", slow_parse)

    response = await client.post(f"{MONOBANK_URL}?format=xls", content=b"PK")

    assert response.status_code == 504
    assert response.json() == {"error": "parse_timeout"}


# --- Kredobank tests (ported from kredobank-parser) ---


async def test_kredobank_parse_synthetic_xlsx(client: AsyncClient) -> None:
    """Return the Kredobank statement summary and normalized transaction details."""
    foreign_debit = _kredo_card_details("EUR", "1.23")
    same_currency = _kredo_card_details("UAH", "1.00")
    foreign_credit = _kredo_card_details("EUR", "0.87")
    body = _build_kredobank_xlsx(
        ("12.01.2025", "DEMO-1", foreign_debit, -5),
        ("13.01.2025", "DEMO-2", same_currency, 1),
        ("14.01.2025", "DEMO-3", None, -2.5),
        ("15.01.2025", "DEMO-4", foreign_credit, 1),
    )

    response = await client.post(
        f"{KREDOBANK_URL}?format=xlsx",
        content=body,
        headers={"Content-Type": "application/octet-stream"},
    )

    assert response.status_code == 200
    assert response.json() == {
        "content_sha256": sha256(body).hexdigest(),
        "summary": {
            "account_iban": SYNTHETIC_IBAN,
            "currency": "UAH",
            "period_start": "2025-01-01",
            "period_end": "2025-01-31",
            "opening_balance": 10000,
            "closing_balance": 9450,
        },
        "transactions": [
            {
                "external_id": "2025-01-12:DEMO-1",
                "transaction_date": "2025-01-10",
                "booked_at": "2025-01-10T10:15:00+02:00",
                "amount_minor": -500,
                "original_amount_minor": -123,
                "original_currency": "EUR",
                "description": foreign_debit,
                "payee": "DEMO SHOP",
            },
            {
                "external_id": "2025-01-13:DEMO-2",
                "transaction_date": "2025-01-10",
                "booked_at": "2025-01-10T10:15:00+02:00",
                "amount_minor": 100,
                "original_amount_minor": None,
                "original_currency": None,
                "description": same_currency,
                "payee": "DEMO SHOP",
            },
            {
                "external_id": "2025-01-14:DEMO-3",
                "transaction_date": "2025-01-14",
                "booked_at": None,
                "amount_minor": -250,
                "original_amount_minor": None,
                "original_currency": None,
                "description": "Kredobank",
                "payee": None,
            },
            {
                "external_id": "2025-01-15:DEMO-4",
                "transaction_date": "2025-01-10",
                "booked_at": "2025-01-10T10:15:00+02:00",
                "amount_minor": 100,
                "original_amount_minor": 87,
                "original_currency": "EUR",
                "description": foreign_credit,
                "payee": "DEMO SHOP",
            },
        ],
    }


async def test_kredobank_pdf_normalizes_blank_document_numbers(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Allow blank PDF document numbers and remove the upload after parsing."""
    body = b"%PDF synthetic statement"
    parsed_files: list[Path] = []
    day = date(2025, 1, 1)
    row = KredoTransaction(date=day, posted_date=day, doc_number="", details=" ", amount=-500)
    summary = KredoSummary(
        account_iban=f" ua {SYNTHETIC_IBAN[2:]} ",
        currency="UAH",
        period_start=day,
        period_end=day,
        generated_at=None,
        opening_balance=10000,
        closing_balance=9000,
        credit_limit=0,
        debt=0,
        total_expenses=1000,
        total_income=0,
    )

    def parse_statement(path: str, *, mode: ParseMode) -> KredoStatement:
        upload = Path(path)
        assert upload.suffix == ".pdf"
        assert upload.parent == Path(gettempdir())
        assert upload.read_bytes() == body
        assert mode == "details"
        parsed_files.append(upload)
        return KredoStatement((row, row), summary)

    monkeypatch.setattr(kredobank_api, "parse_statement", parse_statement)

    response = await client.post(f"{KREDOBANK_URL}?format=pdf", content=body)

    assert response.status_code == 200
    result = response.json()
    assert result["summary"]["account_iban"] == SYNTHETIC_IBAN
    assert [r["external_id"] for r in result["transactions"]] == [None, None]
    assert all(r["description"] == "Kredobank" for r in result["transactions"])
    assert len(parsed_files) == 1
    assert not parsed_files[0].exists()


@pytest.mark.parametrize(
    ("file_format", "body"),
    [
        ("xlsx", b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1legacy"),
        ("xlsx", b"%PDF other format"),
        ("pdf", b"PK other format"),
        ("pdf", b""),
    ],
)
async def test_kredobank_rejects_bad_magic(
    client: AsyncClient, file_format: str, body: bytes
) -> None:
    """Reject a body that does not start with the expected Kredobank file signature."""
    response = await client.post(KREDOBANK_URL, params={"format": file_format}, content=body)

    assert response.status_code == 422
    assert response.json() == {"error": "invalid_magic_bytes"}


@pytest.mark.parametrize("params", [{"format": "csv"}, {"format": "xls"}, {}])
async def test_kredobank_rejects_unsupported_format(
    client: AsyncClient, params: dict[str, str]
) -> None:
    """Reject missing or unsupported Kredobank file formats."""
    response = await client.post(KREDOBANK_URL, params=params, content=b"PK")

    assert response.status_code == 422
    assert response.json() == {"error": "unsupported_format"}


async def test_kredobank_rejects_missing_summary_before_checking_balance(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Reject a Kredobank statement without a summary before checking the balance."""
    statement = Mock(spec=KredoStatement, summary=None)
    statement.is_balanced.side_effect = AssertionError("Balance check ran without a summary")
    monkeypatch.setattr(kredobank_api, "parse_statement", lambda _path, **_kwargs: statement)

    response = await client.post(f"{KREDOBANK_URL}?format=xlsx", content=b"PK")

    assert response.status_code == 422
    assert response.json() == {"error": "missing_summary"}


@pytest.mark.parametrize(
    ("rows", "closing_balance", "error"),
    [
        ([("12.01.2025", "DEMO-1", "DEMO", -5)], 96, "unbalanced_statement"),
        ([("12.01.2025", "DEMO-1", "DEMO", 0)], 100, "zero_amount_transaction"),
        ([("12.01.2025", "DEMO-1", "DEMO", -5)] * 2, 90, "duplicate_external_id"),
    ],
)
async def test_kredobank_rejects_invalid_statements(
    client: AsyncClient, rows: list[KredoRow], closing_balance: float, error: str
) -> None:
    """Reject Kredobank statements that fail transaction or balance checks."""
    body = _build_kredobank_xlsx(*rows, closing_balance=closing_balance)

    response = await client.post(f"{KREDOBANK_URL}?format=xlsx", content=body)

    assert response.status_code == 422
    assert response.json() == {"error": error}


@pytest.mark.parametrize(
    "exception_type", [ValueError, TypeError, OSError, RuntimeError, InvalidOperation]
)
async def test_kredobank_parser_errors_do_not_expose_statement_data(
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    exception_type: type[Exception],
) -> None:
    """Hide Kredobank parser error details and remove the upload after a failure."""
    parsed_files: list[Path] = []
    sensitive_detail = f"synthetic private data {SYNTHETIC_IBAN}"

    def fail_parsing(path: str, *, mode: ParseMode) -> KredoStatement:
        assert mode == "details"
        parsed_files.append(Path(path))
        raise exception_type(sensitive_detail)

    monkeypatch.setattr(kredobank_api, "parse_statement", fail_parsing)

    response = await client.post(f"{KREDOBANK_URL}?format=xlsx", content=b"PK")

    assert response.status_code == 422
    assert response.json() == {
        "error": "parse_error",
        "detail": "Unable to parse the statement.",
    }
    assert sensitive_detail not in caplog.text
    assert len(parsed_files) == 1
    assert not parsed_files[0].exists()


async def test_kredobank_suppresses_upstream_document_number_logs(
    client: AsyncClient, caplog: pytest.LogCaptureFixture
) -> None:
    """Do not log document numbers from Kredobank parser warnings."""
    details = _kredo_card_details("EUR", "1.23", stamp="02012025 101500")
    body = _build_kredobank_xlsx(
        ("12.01.2025", "PRIVATE-DEMO-DOC", details, -5), closing_balance=95
    )

    response = await client.post(f"{KREDOBANK_URL}?format=xlsx", content=body)

    assert response.status_code == 200
    assert response.json()["transactions"][0]["booked_at"] is None
    assert "PRIVATE-DEMO-DOC" not in caplog.text


async def test_kredobank_malformed_pdf_does_not_log_parser_diagnostics(
    client: AsyncClient, capfd: pytest.CaptureFixture[str]
) -> None:
    """Suppress native parser diagnostics for a malformed Kredobank PDF."""
    response = await client.post(f"{KREDOBANK_URL}?format=pdf", content=b"%PDF-1.7\ninvalid\n")

    assert response.status_code == 422
    assert response.json()["error"] == "parse_error"
    assert capfd.readouterr() == ("", "")


async def test_kredobank_rejects_oversized_payload_without_content_length(
    client: AsyncClient,
) -> None:
    """Reject a Kredobank body that exceeds 10 MiB without Content-Length."""

    async def body() -> AsyncIterator[bytes]:
        yield b"PK"
        for _ in range(10):
            yield b"\0" * (1024 * 1024)

    response = await client.post(f"{KREDOBANK_URL}?format=xlsx", content=body())

    assert response.status_code == 413
    assert response.json() == {"error": "payload_too_large"}
