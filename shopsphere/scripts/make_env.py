"""Creates .env from .env.example and fills empty secrets with random values. Never overwrites a value that is set.

    python scripts/make_env.py
"""

from __future__ import annotations

import secrets
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
GENERATED = {
    "SHOPSPHERE_ADMIN_TOKEN": lambda: secrets.token_urlsafe(24),
    "SHOPSPHERE_JWT_SIGNING_KEY": lambda: secrets.token_hex(32),
    "SHOPSPHERE_WEBHOOK_SECRET": lambda: secrets.token_urlsafe(24),
}


def main() -> None:
    env_file = ROOT / ".env"
    source = env_file if env_file.exists() else ROOT / ".env.example"
    lines = []
    for line in source.read_text().splitlines():
        key, sep, value = line.partition("=")
        if sep and not line.lstrip().startswith("#") and key in GENERATED and not value.strip():
            line = f"{key}={GENERATED[key]()}"
        lines.append(line)
    env_file.write_text("\n".join(lines) + "\n")
    env_file.chmod(0o600)
    print(f"{env_file.relative_to(ROOT)} is ready")


if __name__ == "__main__":
    main()
