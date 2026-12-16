"""Serve Monobank and Kredobank statement parsers over HTTP."""

from collections.abc import Callable
from http import HTTPStatus
from typing import Annotated

from anyio import CapacityLimiter, fail_after, to_thread
from fastapi import FastAPI, Query, Request
from fastapi.responses import JSONResponse

from api.errors import StatementError
from api.kredobank import parse_kredobank
from api.monobank import parse_monobank
from monobank_parser import is_pdf_bytes

MAX_PAYLOAD_BYTES = 10 * 1024 * 1024
PARSE_TIMEOUT_SECONDS = 60.0
KREDOBANK_MAGIC = {"xlsx": b"PK", "pdf": b"%PDF"}
MONOBANK_FORMATS = frozenset({"pdf", "xls", "xlsx", "csv"})

app = FastAPI()
# Bound both upload buffering and concurrent parser execution to protect the 512 MiB pod limit.
parse_limiter = CapacityLimiter(1)


def _content_length_exceeds_limit(request: Request) -> bool:
    """Return whether the Content-Length header exceeds MAX_PAYLOAD_BYTES."""
    raw = request.headers.get("content-length")
    if raw is None:
        return False
    try:
        return int(raw) > MAX_PAYLOAD_BYTES
    except ValueError:
        return False


async def _read_bounded_body(request: Request) -> bytearray | None:
    """Read request body up to MAX_PAYLOAD_BYTES or return None if oversized."""
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > MAX_PAYLOAD_BYTES:
            return None
        body.extend(chunk)
    return body


def _valid_monobank_magic(body: bytearray, file_format: str) -> bool:
    """Validate file signature bytes for the requested Monobank format."""
    if not body:
        return False
    if file_format == "pdf":
        return is_pdf_bytes(body)
    if file_format in {"xls", "xlsx"}:
        return body.startswith(b"PK")
    if file_format == "csv":
        return not body.startswith((b"PK", b"%PDF", b"\xd0\xcf\x11\xe0"))
    return False


def _statement_error_response(exc: StatementError) -> JSONResponse:
    """Build a 422 JSON response from a StatementError."""
    error = {"error": exc.code}
    if exc.detail is not None:
        error["detail"] = exc.detail
    return JSONResponse(error, status_code=HTTPStatus.UNPROCESSABLE_ENTITY)


def _payload_too_large_response() -> JSONResponse:
    """Build a 413 JSON response for oversized payloads."""
    return JSONResponse(
        {"error": "payload_too_large"}, status_code=HTTPStatus.REQUEST_ENTITY_TOO_LARGE
    )


def _timeout_response() -> JSONResponse:
    """Build a 504 JSON response when statement parsing exceeds the timeout."""
    return JSONResponse({"error": "parse_timeout"}, status_code=HTTPStatus.GATEWAY_TIMEOUT)


@app.get("/healthz")
def healthz() -> dict[str, str]:
    """Return the status of the API."""
    return {"status": "ok"}


async def _handle_parse_request(
    request: Request,
    file_format: str,
    *,
    is_valid_magic: Callable[[bytearray, str], bool],
    parser_fn: Callable[[bytearray, str], dict[str, object]],
) -> JSONResponse:
    """Apply admission limits, magic check, timeout, and error mapping for a parse route."""
    if _content_length_exceeds_limit(request):
        return _payload_too_large_response()

    async with parse_limiter:
        body = await _read_bounded_body(request)
        if body is None:
            return _payload_too_large_response()
        if not is_valid_magic(body, file_format):
            return JSONResponse(
                {"error": "invalid_magic_bytes"}, status_code=HTTPStatus.UNPROCESSABLE_ENTITY
            )
        try:
            with fail_after(PARSE_TIMEOUT_SECONDS):
                result = await to_thread.run_sync(
                    parser_fn, body, file_format, abandon_on_cancel=True
                )
        except TimeoutError:
            return _timeout_response()
        except StatementError as exc:
            return _statement_error_response(exc)

    return JSONResponse(result)


@app.post("/v1/monobank/parse")
async def parse_monobank_route(
    request: Request, file_format: Annotated[str, Query(alias="format")] = ""
) -> JSONResponse:
    """Parse a raw Monobank PDF, XLS, XLSX, or CSV request body."""
    if file_format not in MONOBANK_FORMATS:
        return JSONResponse(
            {"error": "unsupported_format"}, status_code=HTTPStatus.UNPROCESSABLE_ENTITY
        )
    return await _handle_parse_request(
        request,
        file_format,
        is_valid_magic=_valid_monobank_magic,
        parser_fn=parse_monobank,
    )


@app.post("/v1/kredobank/parse")
async def parse_kredobank_route(
    request: Request, file_format: Annotated[str, Query(alias="format")] = ""
) -> JSONResponse:
    """Parse a raw Kredobank PDF or XLSX request body."""
    magic = KREDOBANK_MAGIC.get(file_format)
    if magic is None:
        return JSONResponse(
            {"error": "unsupported_format"}, status_code=HTTPStatus.UNPROCESSABLE_ENTITY
        )
    return await _handle_parse_request(
        request,
        file_format,
        is_valid_magic=lambda body, _fmt: body.startswith(magic),
        parser_fn=parse_kredobank,
    )
