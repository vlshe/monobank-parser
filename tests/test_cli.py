"""Test the monobank-parser CLI."""

import json
from pathlib import Path

import pytest

from monobank_parser.cli import main

SAMPLE_CSV = (
    '"Дата i час операції","Деталі операції",MCC,"Сума в валюті картки (UAH)",'
    '"Сума в валюті операції",Валюта,Курс,"Сума комісій (UAH)",'
    '"Сума кешбеку (UAH)","Залишок після операції"\n'
    '"14.12.2026 09:47:37",DEMO RIDE,4121,-92.0,-92.0,UAH,—,—,0.69,908.00\n'
    '"01.12.2026 08:00:00",DEMO DEPOSIT,4829,1000.0,1000.0,UAH,—,—,—,1000.00\n'
)


def test_cli_json_and_verify(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """Write JSON output to stdout and pass --verify for a balanced statement."""
    csv_path = tmp_path / "statement.csv"
    csv_path.write_text(SAMPLE_CSV, encoding="utf-8")

    code = main([str(csv_path), "--verify"])

    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert len(payload) == 2
    assert payload[0]["details"] == "DEMO RIDE"
    assert payload[0]["amount"] == -9200


def test_cli_verify_fails_when_summary_is_missing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Return exit code 1 when --verify runs on a statement with summary=None."""
    csv_path = tmp_path / "empty.csv"
    csv_path.write_text("", encoding="utf-8")

    code = main([str(csv_path), "--verify"])

    assert code == 1
    assert "missing summary" in capsys.readouterr().err


def test_cli_verify_fails_when_csv_has_no_balance_evidence(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Return exit code 1 when --verify runs on a CSV with dash balances."""
    no_balance_csv = (
        '"Дата i час операції","Деталі операції",MCC,"Сума в валюті картки (UAH)",'
        '"Сума в валюті операції",Валюта,Курс,"Сума комісій (UAH)",'
        '"Сума кешбеку (UAH)","Залишок після операції"\n'
        '"14.12.2026 09:47:37",DEMO RIDE,4121,-92.0,-92.0,UAH,—,—,0.69,-\n'
        '"01.12.2026 08:00:00",DEMO DEPOSIT,4829,1000.0,1000.0,UAH,—,—,—,-\n'
    )
    csv_path = tmp_path / "no-balances.csv"
    csv_path.write_text(no_balance_csv, encoding="utf-8")

    verify_code = main([str(csv_path), "--verify"])
    verify_captured = capsys.readouterr()

    assert verify_code == 1
    assert (
        "error: balance verification failed for no-balances.csv (income=100000, expenses=9200)"
        in verify_captured.err
    )

    parse_code = main([str(csv_path)])
    parse_captured = capsys.readouterr()

    assert parse_code == 0
    assert len(json.loads(parse_captured.out)) == 2


def test_cli_csv_output_to_file(tmp_path: Path) -> None:
    """Write CSV output to a nested target path."""
    csv_path = tmp_path / "statement.csv"
    csv_path.write_text(SAMPLE_CSV, encoding="utf-8")
    out_path = tmp_path / "nested" / "out.csv"

    code = main([str(csv_path), "-f", "csv", "-o", str(out_path)])

    assert code == 0
    lines = out_path.read_text(encoding="utf-8").splitlines()
    assert lines[0].startswith("date,operation_at,details,mcc,amount,currency")
    assert len(lines) == 3


def test_cli_empty_directory_warns(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """Return exit code 0 and emit a warning for an empty directory."""
    code = main([str(tmp_path)])
    captured = capsys.readouterr()

    assert code == 0
    assert json.loads(captured.out) == []
    assert "warning:" in captured.err


def test_cli_unsupported_extension_fails(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Return exit code 1 for an unsupported file extension."""
    bad_file = tmp_path / "notes.txt"
    bad_file.write_text("hello", encoding="utf-8")

    code = main([str(bad_file)])

    assert code == 1
    assert "error:" in capsys.readouterr().err


def test_cli_conflicting_currency_override_fails(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Return exit code 1 and print no statement values for a conflicting --currency."""
    csv_path = tmp_path / "statement.csv"
    csv_path.write_text(SAMPLE_CSV, encoding="utf-8")

    code = main([str(csv_path), "--verify", "--currency", "USD"])

    captured = capsys.readouterr()
    assert code == 1
    assert captured.out == ""
    assert captured.err.startswith("error: failed to parse statement.csv:")
    assert "conflicts" in captured.err
    assert "DEMO" not in captured.err
    assert "908" not in captured.err
