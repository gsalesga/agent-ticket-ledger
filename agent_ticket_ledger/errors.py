"""Error type shared by the engine, the CLI and the contracts validator."""

from __future__ import annotations

from typing import Any


class LedgerError(Exception):
    """A domain error with a stable machine-readable code.

    Codes used by the engine:
      INVALID_ENVELOPE, INVALID_PAYLOAD, UNKNOWN_OPERATION, PERMISSION_DENIED,
      NOT_FOUND, CONFLICT, TICKET_LOCKED, REQUIRED_PENDING, DUPLICATE_REQUEST,
      INTEGRITY_ERROR, DB_NOT_INITIALIZED, ALREADY_INITIALIZED, DB_BUSY, INTERNAL.
    """

    def __init__(self, code: str, message: str, details: Any = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details

    def as_dict(self) -> dict:
        out = {"code": self.code, "message": self.message}
        if self.details is not None:
            out["details"] = self.details
        return out
