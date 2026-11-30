"""Stable error codes and exit statuses for the Factory CLI contract."""

from __future__ import annotations

EXIT_OK = 0
EXIT_UNEXPECTED = 1
EXIT_INVALID_INPUT = 2
EXIT_CONFLICT = 3
EXIT_NOT_FOUND = 4


class FactoryError(Exception):
    """An expected failure with a stable code, exit status, and optional details."""

    exit_code = EXIT_UNEXPECTED

    def __init__(self, code: str, message: str, *, exit_code: int | None = None, **details):
        super().__init__(message)
        self.code = code
        self.message = message
        if exit_code is not None:
            self.exit_code = exit_code
        self.details = details


class InvalidInput(FactoryError):
    exit_code = EXIT_INVALID_INPUT


class Conflict(FactoryError):
    """Project, install, ownership, or capability conflicts (exit 3)."""

    exit_code = EXIT_CONFLICT


class NotFound(FactoryError):
    exit_code = EXIT_NOT_FOUND
