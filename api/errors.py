"""Define shared API error types."""


class StatementError(Exception):
    """Describe a statement error that the API can return."""

    def __init__(self, code: str, detail: str | None = None) -> None:
        """Set the error code and optional public detail."""
        super().__init__(code)
        self.code = code
        self.detail = detail
