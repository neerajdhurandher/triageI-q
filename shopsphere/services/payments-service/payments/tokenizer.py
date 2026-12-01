"""Card tokenization. `tokenize_card` is a named fault point: a bad deploy raises here."""

from __future__ import annotations

import hashlib

from shopsphere_common.faults import FaultEngine


def tokenize_card(faults: FaultEngine, card: dict) -> str:
    """Returns a fake `tok_test_...` token. Card numbers are never accepted, stored or logged."""
    faults.check("payments.tokenize_card")
    digest = hashlib.sha256(
        f"{card['brand']}|{card['last4']}|{card['exp_month']}|{card['exp_year']}".encode()
    ).hexdigest()
    return f"tok_test_{digest[:16]}"
