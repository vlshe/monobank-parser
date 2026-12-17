"""Serve the Monobank statement parser over HTTP."""

import asyncio
import contextlib
import json
import logging
import os
import signal
import sys
from collections.abc import Callable
from http import HTTPStatus
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Annotated, NoReturn

from anyio import CancelScope, CapacityLimiter, fail_after
from fastapi import FastAPI, Query, Request
from fastapi.responses import JSONResponse

from api.errors import StatementError

MAX_PAYLOAD_BYTES = 10 * 1024 * 1024
PARSE_TIMEOUT_SECONDS = 60.0
BODY_READ_TIMEOUT_SECONDS = 30.0
WORKER_KILL_GRACE_SECONDS = 2.0
DRAIN_CHUNK_BYTES = 64 * 1024
IO_CHUNK_BYTES = 64 * 1024
MAX_WORKER_OUTPUT_BYTES = 8 * 1024 * 1024
WORKER_OUTPUT_TOO_LARGE_EXIT_CODE = 3
PDF_MAGIC = b"%PDF-"
CMS_PREFIX = b"\x30"
PROJECT_ROOT = Path(__file__).resolve().parent.parent
MONOBANK_FORMATS = frozenset({"pdf", "xls", "xlsx", "csv"})

logger = logging.getLogger(__name__)
app = FastAPI()
_cleanup_tasks: set[asyncio.Task[None]] = set()
# Bound upload buffering and concurrent parser execution to protect the 512 MiB pod limit.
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
        return body.startswith((PDF_MAGIC, CMS_PREFIX))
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


def _request_timeout_response() -> JSONResponse:
    """Build a 408 JSON response when the upload body is not received in time."""
    return JSONResponse({"error": "request_timeout"}, status_code=HTTPStatus.REQUEST_TIMEOUT)


def _internal_error_response() -> JSONResponse:
    """Build a generic 500 JSON response without diagnostics."""
    return JSONResponse({"error": "internal_error"}, status_code=HTTPStatus.INTERNAL_SERVER_ERROR)


def _timeout_response() -> JSONResponse:
    """Build a 504 JSON response when statement parsing exceeds the timeout."""
    return JSONResponse({"error": "parse_timeout"}, status_code=HTTPStatus.GATEWAY_TIMEOUT)


@app.get("/healthz")
def healthz() -> dict[str, str]:
    """Return the status of the API."""
    return {"status": "ok"}


class _Slot:
    """Hold one parse limiter token that a cleanup task can take over."""

    def __init__(self) -> None:
        """Start without a token."""
        self._held = False
        self._detached = False

    async def acquire(self) -> None:
        """Take the limiter token."""
        await parse_limiter.acquire_on_behalf_of(self)
        self._held = True

    def detach(self) -> None:
        """Transfer the duty to release the token to the worker cleanup task."""
        self._detached = True

    def release(self) -> None:
        """Release the token once."""
        if self._held:
            self._held = False
            parse_limiter.release_on_behalf_of(self)

    def release_unless_detached(self) -> None:
        """Release the token unless a cleanup task owns it."""
        if not self._detached:
            self.release()


async def _discard(stream: asyncio.StreamReader) -> None:
    """Read and drop output until end of file."""
    while await stream.read(DRAIN_CHUNK_BYTES):
        pass


async def _stop_worker(proc: asyncio.subprocess.Process) -> None:
    """Drain output, terminate the worker, escalate to SIGKILL after the grace period, and reap."""
    drain = asyncio.create_task(_discard(proc.stdout)) if proc.stdout is not None else None
    if proc.stdin is not None:
        proc.stdin.close()
    if proc.returncode is None:
        with contextlib.suppress(ProcessLookupError):
            proc.send_signal(signal.SIGTERM)
        try:
            await asyncio.wait_for(proc.wait(), WORKER_KILL_GRACE_SECONDS)
        except TimeoutError:
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
    await proc.wait()
    if drain is not None:
        drain.cancel()
        await asyncio.gather(drain, return_exceptions=True)


async def _finish_worker(
    proc: asyncio.subprocess.Process, tmp: TemporaryDirectory[str], slot: _Slot
) -> None:
    """Reap the worker, then delete its temp directory and release the limiter token."""
    try:
        await _stop_worker(proc)
    finally:
        tmp.cleanup()
        slot.release()


def _invalid_worker_output() -> NoReturn:
    """Raise a generic error for output that is not a valid worker envelope."""
    message = "Invalid worker output."
    raise RuntimeError(message)


def _decode_envelope(output: bytes) -> dict[str, object]:
    """Return the parsed result or raise StatementError for a statement error envelope."""
    try:
        envelope = json.loads(output)
    except ValueError:
        _invalid_worker_output()
    if not isinstance(envelope, dict) or not isinstance(envelope.get("ok"), bool):
        _invalid_worker_output()
    if envelope["ok"]:
        result = envelope.get("result")
        if not isinstance(result, dict):
            _invalid_worker_output()
        return result
    code, detail = envelope.get("code"), envelope.get("detail")
    if not isinstance(code, str) or not (detail is None or isinstance(detail, str)):
        _invalid_worker_output()
    raise StatementError(code=code, detail=detail)


def _output_too_large() -> NoReturn:
    """Raise the statement error for a worker envelope that exceeds the output cap."""
    raise StatementError(code="output_too_large")


async def _feed_stdin(stdin: asyncio.StreamWriter, body: bytearray) -> None:
    """Write the upload to the worker in chunks and close its stdin."""
    view = memoryview(body)
    try:
        for start in range(0, len(view), IO_CHUNK_BYTES):
            stdin.write(view[start : start + IO_CHUNK_BYTES])
            await stdin.drain()
        stdin.close()
    except (BrokenPipeError, ConnectionResetError):
        return
    finally:
        view.release()


async def _read_stdout(stdout: asyncio.StreamReader) -> bytes | None:
    """Read worker output in chunks; return None as soon as it exceeds the output cap."""
    chunks: list[bytes] = []
    total = 0
    while chunk := await stdout.read(IO_CHUNK_BYTES):
        total += len(chunk)
        if total > MAX_WORKER_OUTPUT_BYTES:
            return None
        chunks.append(chunk)
    return b"".join(chunks)


async def _cancel_and_wait(tasks: list[asyncio.Task[object]]) -> None:
    """Cancel the tasks and wait until all have finished, even across repeated cancellation."""
    for task in tasks:
        task.cancel()
    cancelled = False
    pending = set(tasks)
    while pending:
        try:
            _, pending = await asyncio.wait(pending)
        except asyncio.CancelledError:
            cancelled = True
    for task in tasks:
        if not task.cancelled():
            task.exception()
    if cancelled:
        raise asyncio.CancelledError


async def _communicate(proc: asyncio.subprocess.Process, body: bytearray) -> bytes:
    """Feed stdin and read bounded stdout concurrently, then wait for the worker to exit."""
    if proc.stdin is None or proc.stdout is None:
        _invalid_worker_output()
    writer = asyncio.create_task(_feed_stdin(proc.stdin, body))
    reader = asyncio.create_task(_read_stdout(proc.stdout))
    try:
        output = await reader
        if output is None:
            _output_too_large()
        await proc.wait()
    finally:
        with CancelScope(shield=True):
            await _cancel_and_wait([writer, reader])
    return output


async def _run_worker(
    bank: str, file_format: str, body: bytearray, slot: _Slot
) -> dict[str, object]:
    """Parse the upload in a worker process that a shielded task always reaps and cleans up."""
    tmp = TemporaryDirectory(prefix="parse-", ignore_cleanup_errors=True)
    try:
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            "api._worker",
            bank,
            file_format,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            env={**os.environ, "TMPDIR": tmp.name},
            cwd=PROJECT_ROOT,
        )
    except BaseException:
        tmp.cleanup()
        raise
    slot.detach()
    output = b""
    try:
        with fail_after(PARSE_TIMEOUT_SECONDS):
            output = await _communicate(proc, body)
    finally:
        cleanup = asyncio.create_task(_finish_worker(proc, tmp, slot))
        _cleanup_tasks.add(cleanup)
        cleanup.add_done_callback(_cleanup_tasks.discard)
        await asyncio.shield(cleanup)
    if proc.returncode == WORKER_OUTPUT_TOO_LARGE_EXIT_CODE:
        _output_too_large()
    if proc.returncode != 0:
        logger.warning("Worker failed with return code %s.", proc.returncode)
        message = "Worker failed."
        raise RuntimeError(message)
    return _decode_envelope(output)


async def _worker_response(
    bank: str, file_format: str, body: bytearray, slot: _Slot
) -> JSONResponse:
    """Run the worker and map its outcome to a JSON response."""
    try:
        result = await _run_worker(bank, file_format, body, slot)
    except TimeoutError:
        return _timeout_response()
    except StatementError as exc:
        return _statement_error_response(exc)
    except (RuntimeError, OSError):
        return _internal_error_response()
    return JSONResponse(result)


async def _admit_and_read(request: Request) -> bytearray | JSONResponse:
    """Read the bounded body under the body deadline or return the error response."""
    try:
        with fail_after(BODY_READ_TIMEOUT_SECONDS):
            body = await _read_bounded_body(request)
    except TimeoutError:
        return _request_timeout_response()
    if body is None:
        return _payload_too_large_response()
    return body


async def _handle_parse_request(
    request: Request,
    bank: str,
    file_format: str,
    *,
    is_valid_magic: Callable[[bytearray, str], bool],
) -> JSONResponse:
    """Apply admission limits, magic check, timeouts, worker isolation, and error mapping."""
    if _content_length_exceeds_limit(request):
        return _payload_too_large_response()

    slot = _Slot()
    await slot.acquire()
    try:
        body = await _admit_and_read(request)
        if isinstance(body, JSONResponse):
            return body
        if not is_valid_magic(body, file_format):
            return JSONResponse(
                {"error": "invalid_magic_bytes"}, status_code=HTTPStatus.UNPROCESSABLE_ENTITY
            )
        return await _worker_response(bank, file_format, body, slot)
    finally:
        slot.release_unless_detached()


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
        request, "monobank", file_format, is_valid_magic=_valid_monobank_magic
    )
