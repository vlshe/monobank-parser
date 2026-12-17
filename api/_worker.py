"""Parse one statement upload in an isolated process and print one JSON envelope."""

import importlib
import json
import os
import sys

from api.errors import StatementError

USAGE_EXIT_CODE = 2
SETUP_FAILURE_EXIT_CODE = 1
OUTPUT_TOO_LARGE_EXIT_CODE = 3
MAX_OUTPUT_BYTES = 8 * 1024 * 1024
MAX_ADDRESS_SPACE_BYTES = 4 * 1024 * 1024 * 1024
THREAD_LIMIT_VARIABLES = ("OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS")


def _limit_resources() -> bool:
    """Limit worker threads and address space; return whether the limits are in force."""
    for name in THREAD_LIMIT_VARIABLES:
        os.environ[name] = "1"
    if not sys.platform.startswith("linux"):
        return False
    try:
        resource = importlib.import_module("resource")
        soft, hard = resource.getrlimit(resource.RLIMIT_AS)
        new_hard = MAX_ADDRESS_SPACE_BYTES if hard == resource.RLIM_INFINITY else hard
        new_hard = min(new_hard, MAX_ADDRESS_SPACE_BYTES)
        new_soft = new_hard if soft == resource.RLIM_INFINITY else min(soft, new_hard)
        resource.setrlimit(resource.RLIMIT_AS, (new_soft, new_hard))
    except (ImportError, AttributeError, OSError, ValueError):
        return False
    return True


def _detach_stdout() -> int:
    """Move the real stdout to a private descriptor and point fd 1 at the null device."""
    envelope_fd = os.dup(1)
    null_fd = os.open(os.devnull, os.O_WRONLY)
    os.dup2(null_fd, 1)
    os.close(null_fd)
    return envelope_fd


def _write_envelope(fd: int, envelope: dict[str, object]) -> bool:
    """Stream the JSON envelope to the descriptor; return False if it exceeds the output cap."""
    written = 0
    with os.fdopen(fd, "wb") as out:
        for chunk in json.JSONEncoder().iterencode(envelope):
            data = chunk.encode("utf-8")
            written += len(data)
            if written > MAX_OUTPUT_BYTES:
                return False
            out.write(data)
    return True


def _finish(fd: int, envelope: dict[str, object]) -> int:
    """Write the envelope and return the process exit code."""
    return 0 if _write_envelope(fd, envelope) else OUTPUT_TOO_LARGE_EXIT_CODE


def main(argv: list[str]) -> int:
    """Read the upload from stdin, parse it, and write the envelope."""
    if len(argv) != len(("bank", "format")) or argv[0] != "monobank":
        return USAGE_EXIT_CODE
    _, file_format = argv
    if not _limit_resources():
        return SETUP_FAILURE_EXIT_CODE
    parse_monobank = importlib.import_module("api.monobank").parse_monobank
    is_pdf_bytes = importlib.import_module("monobank_parser").is_pdf_bytes
    envelope_fd = _detach_stdout()
    body = bytearray(sys.stdin.buffer.read())
    envelope: dict[str, object]
    if file_format == "pdf" and not is_pdf_bytes(body):
        return _finish(envelope_fd, {"ok": False, "code": "invalid_magic_bytes", "detail": None})
    try:
        envelope = {"ok": True, "result": parse_monobank(body, file_format)}
    except StatementError as exc:
        envelope = {"ok": False, "code": exc.code, "detail": exc.detail}
    return _finish(envelope_fd, envelope)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
