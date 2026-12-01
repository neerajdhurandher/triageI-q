import re
import time
from datetime import datetime

DAY = 86_400_000
UNITS = {"s": 1000, "m": 60_000, "h": 3_600_000, "d": DAY}


class LogError(ValueError):
    def __init__(self, code: str, message: str, status: int = 400):
        super().__init__(f"{code}: {message}")
        self.code, self.message, self.status = code, message, status


def now_ms() -> int:
    return time.time_ns() // 1_000_000


def timestamp(value: object) -> int:
    if type(value) is int and 0 <= value <= 253402300799999:
        return value
    if isinstance(value, str):
        try:
            dt = datetime.fromisoformat(value)
            if dt.tzinfo is not None:
                return timestamp(round(dt.timestamp() * 1000))
        except (ValueError, OverflowError, OSError):
            pass
    raise ValueError("expected epoch milliseconds or ISO-8601 with timezone")


def span_ms(value: str) -> int:
    m = re.fullmatch(r"([1-9]\d{0,8})([smhd])", value)
    if not m:
        raise LogError("INVALID_QUERY", "expected a positive span, e.g. 1m")
    return int(m[1]) * UNITS[m[2]]


def time_range(start: str | int, end: str | int) -> tuple[int, int]:
    now = now_ms()

    def resolve(value: str | int) -> int:
        if isinstance(value, str):
            if value == "now":
                return now
            if re.fullmatch(r"\d{1,9}[smhd]", value):
                return now - int(value[:-1]) * UNITS[value[-1]]
        return timestamp(value)

    try:
        lo, hi = resolve(start), resolve(end)
    except ValueError as exc:
        raise LogError("INVALID_TIME_RANGE", str(exc)) from exc
    if not 0 <= hi - lo <= 8 * DAY:
        raise LogError("INVALID_TIME_RANGE", "start must precede end by at most 8 days")
    return lo, hi
