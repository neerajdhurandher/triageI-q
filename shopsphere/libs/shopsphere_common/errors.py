from __future__ import annotations

import traceback
from pathlib import Path

_COMMON_DIR = str(Path(__file__).resolve().parent)


class ApiError(Exception):
    """Business error rendered as `{"error": code, "message": message}`."""

    def __init__(self, status: int, code: str, message: str = "", *, headers: dict | None = None, **extra):
        super().__init__(message or code)
        self.status = status
        self.code = code
        self.message = message or code
        self.headers = headers
        self.extra = extra


def format_location(filename: str, function: str) -> str:
    return "/".join(Path(filename).parts[-2:]) + ":" + function


def error_location(exc: BaseException) -> str:
    """Stable synthetic code location: innermost frame outside the shared library."""
    frames = traceback.extract_tb(exc.__traceback__)
    if not frames:
        return "unknown:unknown"
    for frame in reversed(frames):
        if not frame.filename.startswith(_COMMON_DIR) and "site-packages" not in frame.filename:
            return format_location(frame.filename, frame.name)
    return format_location(frames[-1].filename, frames[-1].name)


def error_stack(exc: BaseException, limit: int = 2048) -> str:
    return "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))[-limit:]
