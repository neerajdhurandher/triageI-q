import hashlib
import random
from datetime import datetime, timezone

_ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"


def new_id(prefix: str, length: int = 8) -> str:
    return f"{prefix}_" + "".join(random.choices(_ALPHABET, k=length))


def user_ref(user_id: str) -> str:
    """Hash of the synthetic user id. Logs never carry names or addresses."""
    return "u_" + hashlib.sha256(user_id.encode()).hexdigest()[:12]


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def iso_ms(dt: datetime | None = None) -> str:
    dt = dt or utc_now()
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.") + f"{dt.microsecond // 1000:03d}Z"


def iso_s(dt: datetime | None = None) -> str:
    dt = dt or utc_now()
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))
