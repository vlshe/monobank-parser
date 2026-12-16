"""Test Monobank XLS and XLSX statement parsing."""

import warnings
from datetime import date
from io import BytesIO
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

import pytest
from openpyxl import Workbook

from monobank_parser import parse_statement, parse_statement_xls_bytes, parse_xls
from monobank_parser.xls import MAX_UNCOMPRESSED_XLS_BYTES

SYNTHETIC_IBAN = "UA" + "0" * 27


def _build_monobank_xls(
    *,
    closing_balance: str = "1 408.00 UAH",
    header_currency: str = "UAH",
    first_row: list[object] | None = None,
) -> bytes:
    """Build a synthetic OOXML workbook matching Monobank's .xls layout."""
    wb = Workbook()
    ws = wb.worksheets[0]
    ws.append(["Клієнт: DEMO CLIENT"])
    ws.append([f"Рахунок: {SYNTHETIC_IBAN}"])
    ws.append(["Період: 01.12.2026 \u2013 15.12.2026"])
    ws.append(["Кредитнии\u0306 ліміт (станом на 15.12.2026): 50 000.00 UAH"])
    ws.append(["Заборгованість (станом на 15.12.2026): 0.00 UAH"])
    ws.append(["Баланс на початок періоду: 1 000.00 UAH"])
    ws.append([f"Баланс на кінець періоду: {closing_balance}"])
    ws.append([])
    # Include NFD combining diaeresis (ї) as emitted by Monobank.
    ws.append(
        [
            "Дата i час операціі\u0308",
            "Деталі операціі\u0308",
            "MCC",
            f"Сума в валюті картки ({header_currency})",
            "Сума в валюті операціі\u0308",
            "Валюта",
            "Курс",
            f"Сума комісій ({header_currency})",
            f"Сума кешбеку ({header_currency})",
            "Залишок після операції",
        ]
    )
    ws.append(
        first_row
        if first_row is not None
        else [
            "14.12.2026 09:47:37",
            "DEMO SHOP",
            5411.0,
            -92.0,
            -92.0,
            "UAH",
            "—",
            "—",
            0.69,
            1408.0,
        ]
    )
    ws.append(
        ["02.12.2026 10:00:00", "DEMO INCOME", "4829", 500.0, 500.0, "UAH", "—", "—", "—", 1500.0]
    )

    with BytesIO() as buf:
        wb.save(buf)
        wb.close()
        return buf.getvalue()


def test_parse_xls_file_with_xls_suffix_and_float_mcc(tmp_path: Path) -> None:
    """Parse an OOXML Monobank workbook saved with a .xls extension and float MCC."""
    xls_path = tmp_path / "report.xls"
    xls_path.write_bytes(_build_monobank_xls())

    with warnings.catch_warnings(record=True) as recorded:
        warnings.simplefilter("always")
        statement = parse_statement(xls_path)
    txns = parse_xls(xls_path)

    assert recorded == []
    assert len(txns) == 2
    assert statement.is_balanced()
    assert statement.transactions[0].mcc == 5411
    assert statement.summary is not None
    assert statement.summary.account_iban == SYNTHETIC_IBAN
    assert statement.summary.currency == "UAH"
    assert statement.summary.period_start == date(2026, 12, 1)
    assert statement.summary.period_end == date(2026, 12, 15)
    assert statement.summary.opening_balance == 100000
    assert statement.summary.closing_balance == 140800
    assert statement.summary.credit_limit == 5000000
    assert statement.summary.debt == 0


def test_parse_xls_detects_unbalanced_closing_balance() -> None:
    """Report unbalanced when the header closing balance disagrees with transactions."""
    statement = parse_statement_xls_bytes(_build_monobank_xls(closing_balance="9 999.00 UAH"))
    assert not statement.is_balanced()


def test_parse_xls_rejects_malformed_date_row() -> None:
    """Fail with ValueError when a date-like transaction row cannot be parsed."""
    bad_row: list[object] = [
        "14.12.2026 09:47:37",
        "DEMO SHOP",
        5411,
        "-92,00",
        "-92.00",
        "UAH",
        "—",
        "—",
        0.69,
        1408.0,
    ]
    with pytest.raises(ValueError, match="Failed to parse workbook transaction row"):
        parse_statement_xls_bytes(_build_monobank_xls(first_row=bad_row))


def test_parse_xls_rejects_conflicting_currency() -> None:
    """Fail with ValueError when header and table currencies disagree."""
    with pytest.raises(ValueError, match="Conflicting card currencies"):
        parse_statement_xls_bytes(_build_monobank_xls(header_currency="EUR"))


def test_parse_xls_rejects_oversized_uncompressed_archive() -> None:
    """Reject OOXML zip archives whose uncompressed member size exceeds 100 MiB."""
    buf = BytesIO()
    with ZipFile(buf, "w", compression=ZIP_DEFLATED) as archive:
        archive.writestr("xl/worksheets/sheet1.xml", b"0" * (MAX_UNCOMPRESSED_XLS_BYTES + 1024))
    raw = buf.getvalue()

    with pytest.raises(ValueError, match="100 MiB limit"):
        parse_statement_xls_bytes(raw)


def test_rejects_legacy_ole2_xls() -> None:
    """Reject legacy binary OLE2 .xls files with a clear error."""
    with pytest.raises(ValueError, match=r"Legacy binary \.xls"):
        parse_statement_xls_bytes(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1legacy")
