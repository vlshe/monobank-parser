# monobank-parser

Parse Monobank PDF, XLS, XLSX, and CSV account statements with the CLI or Python library.

## Installation

```bash
uv tool install monobank-parser
```

Or with `pip`:

```bash
pip install monobank-parser
```

Local development setup:

```bash
uv sync
```

## CLI Reference

```text
monobank-parser <input> [-f {json,csv}] [-c {UAH,USD,EUR,PLN}] [-o FILE] [--verify]
```

`input` accepts a `.pdf`, `.xls`, `.xlsx`, or `.csv` statement file, or a directory with these formats.
The CLI matches extensions without regard to case.
It processes files in filename order and ignores unrelated files in a directory.
The parser supports CMS/PKCS#7 signed Monobank PDF statements and OOXML workbooks saved with a `.xls` suffix.

Options:
- `-f`, `--format {json,csv}`: output format (default: `json`).
- `-c`, `--currency {UAH,USD,EUR,PLN}`: override the account currency. The override must match a currency the statement declares. A conflicting override is an error. The default comes from the statement header, or uses `UAH`.
- `-o`, `--output FILE`: write UTF-8 output to `FILE`. The CLI creates parent directories as necessary. The default is `stdout`.
- `--verify`: check transaction totals, running balances, and the balance equation (`opening + income - expenses == closing`) against the statement summary. A statement without balance evidence fails verification. A mismatch returns exit code `1`.

### Output Schema

JSON contains an array of transaction objects.
CSV uses the same field names in the order shown below.
If there are no transactions, JSON returns `[]` and CSV returns no output.

```text
date,operation_at,details,mcc,amount,currency,original_amount,original_currency,exchange_rate,commission,cashback,balance
```

- `date`: operation date in `YYYY-MM-DD` format (`Europe/Kyiv`).
- `operation_at`: ISO 8601 operation timestamp with `Europe/Kyiv` offset.
- `details`: transaction description string.
- `mcc`: integer Merchant Category Code or `null`.
- `amount`: signed integer in minor units of the card currency. A negative amount is an expense.
- `currency`: card currency (`UAH`, `USD`, `EUR`, or `PLN`).
- `original_amount`, `original_currency`: operation amount in minor units and its ISO 4217 currency code.
- `exchange_rate`: exchange rate string when present, otherwise `null`.
- `commission`, `cashback`: integer minor units in the card currency.
- `balance`: post-transaction balance in minor units, or `null`.

Exit codes:
- `0`: success. A directory with no statement files emits a warning to `stderr` and an empty result.
- `1`: missing path, unsupported file format, unreadable statement, or `--verify` balance mismatch.

Examples:

```bash
uv run monobank-parser statement.pdf --verify
uv run monobank-parser statement.xls --verify -f csv -o out/transactions.csv
uv run monobank-parser statement.csv --verify
uv run python -m monobank_parser statement.pdf
```

## Library Usage

```python
from monobank_parser import parse_file, parse_statement

statement = parse_statement("statement.pdf")
assert statement.is_balanced()

transactions = parse_file("statement.xls")
```

## HTTP API

The optional HTTP API is not part of the PyPI package.
It serves Monobank statement parsing.
Start it from the repository:

```bash
uv run --locked --group api uvicorn api.main:app --port 8000 --no-access-log
```

Or run the container image with a read-only root filesystem:

```bash
docker run --rm --read-only --tmpfs /tmp:size=64m -p 127.0.0.1:8000:8000 \
  ghcr.io/vlshe/monobank-parser-api:0.1.1
```

Parsing runs in a worker process that writes to a temporary directory under `/tmp`.
Keep `/tmp` writable when the root filesystem is read-only.

Endpoints:
- `GET /healthz`: returns `{"status":"ok"}`.
- `POST /v1/monobank/parse?format=pdf|xls|xlsx|csv`: parses a raw Monobank statement body (max 10 MiB).

```bash
curl --fail-with-body -H 'Content-Type: application/octet-stream' \
  --data-binary @statement.xls 'http://127.0.0.1:8000/v1/monobank/parse?format=xls'
```

The API rejects an upload body that does not arrive within 30 seconds with
`408 {"error": "request_timeout"}`.
Parsing has a 60-second deadline.
When parsing exceeds this deadline, the API kills the worker process and returns
`504 {"error": "parse_timeout"}`.
When the worker process fails or returns invalid output, the API returns
`500 {"error": "internal_error"}`.
The worker limits its JSON output to 8 MiB, including the envelope.
When the output exceeds this cap, the API returns `422 {"error": "output_too_large"}`.
On Linux, the worker also limits its virtual address space to 4 GiB with `RLIMIT_AS`.
This limit applies to virtual memory, not to resident memory.
The pod memory limit is shared by the API and the worker, and the 4 GiB limit does not guarantee that
the pod stays under it.
On other platforms, or if the limit setup fails, the worker fails and the API returns `500`.
A CSV statement without row balances has no balance evidence and returns
`422 {"error": "unbalanced_statement"}` instead of `200`.
Clients that treat HTTP 422 as a failure mark these files as failed.

The API does not provide authentication.
Restrict access to trusted clients.
Run `make check-api` to lint, typecheck, and test the API.

## Development & Release

```bash
make check
make check-api
make build
```

Publishing uses GitHub Actions OIDC Trusted Publishing ([publish.yml](.github/workflows/publish.yml)).
