"""Parse one statement upload in an isolated process and print one JSON envelope."""

import json
import os
import sys

from api.errors import StatementError
from api.monobank import parse_monobank
from monobank_parser import is_pdf_bytes

USAGE_EXIT_CODE = 2


def _detach_stdout() -> int:
    """Move the real stdout to a private descriptor and point fd 1 at the null device."""
    envelope_fd = os.dup(1)
    null_fd = os.open(os.devnull, os.O_WRONLY)
    os.dup2(null_fd, 1)
    os.close(null_fd)
    return envelope_fd


def _write_envelope(fd: int, envelope: dict[str, object]) -> None:
    """Write the JSON envelope to the descriptor."""
    data = json.dumps(envelope).encode("utf-8")
    with os.fdopen(fd, "wb") as out:
        out.write(data)


def main(argv: list[str]) -> int:
    """Read the upload from stdin, parse it, and write the envelope."""
    if len(argv) != len(("bank", "format")) or argv[0] != "monobank":
        return USAGE_EXIT_CODE
    _, file_format = argv
    envelope_fd = _detach_stdout()
    body = bytearray(sys.stdin.buffer.read())
    envelope: dict[str, object]
    if file_format == "pdf" and not is_pdf_bytes(body):
        _write_envelope(envelope_fd, {"ok": False, "code": "invalid_magic_bytes", "detail": None})
        return 0
    try:
        envelope = {"ok": True, "result": parse_monobank(body, file_format)}
    except StatementError as exc:
        envelope = {"ok": False, "code": exc.code, "detail": exc.detail}
    _write_envelope(envelope_fd, envelope)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
