"""Exception hierarchy for lyn-python."""

from __future__ import annotations

from typing import Any


class LynError(Exception):
    """Base error for all Lyn framework exceptions."""


class CompileError(LynError):
    """Raised when a .lynpy file contains a JSX or Python syntax/compile error."""

    def __init__(self, message: str, file: str = "<eval>", line: int = 1, col: int = 1) -> None:
        self.file = file
        self.line = max(1, int(line or 1))
        self.col = max(1, int(col or 1))
        self.raw_message = message
        super().__init__(f"{self.file}:{self.line}:{self.col}: {message}")


class RpcError(LynError):
    """HTTP-status-carrying error raised by Server Functions or endpoints."""

    def __init__(self, message: str, status: int = 400, data: Any = None) -> None:
        self.status = int(status)
        self.data = data
        super().__init__(message)


class AuthError(RpcError):
    """Raised when authentication (401) or authorization (403) fails."""

    def __init__(self, message: str = "Authentication required", status: int = 401) -> None:
        super().__init__(message, status=status)


class RateLimitError(RpcError):
    """Raised when a @rate_limit guard is exceeded (HTTP 429)."""

    def __init__(self, message: str = "Too Many Requests", retry_after: int = 60) -> None:
        self.retry_after = int(retry_after)
        super().__init__(message, status=429, data={"retry_after": self.retry_after})


class ValidationError(RpcError):
    """Raised by validate() with structured field errors (HTTP 422)."""

    def __init__(self, errors: dict[str, list[str]], message: str = "Validation failed") -> None:
        self.errors = errors
        first_msg = message
        for field, msgs in errors.items():
            if msgs:
                first_msg = f"{field} {msgs[0]}"
                break
        super().__init__(first_msg, status=422, data={"errors": errors})
