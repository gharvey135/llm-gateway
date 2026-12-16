"""Virtual API keys.

Teams get a gateway key (`gw-...`), never a provider key. The gateway stores
only the SHA-256 of each virtual key; the plaintext is shown once when minted.
Keys are 256 bits of randomness, so an unsalted fast hash is sufficient: there
is nothing to brute-force the way there would be with a human password."""

from __future__ import annotations

import hashlib
import secrets

PREFIX = "gw-"


def hash_key(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


def mint_key() -> tuple[str, str]:
    """Returns (plaintext key, sha256 hex digest)."""
    key = PREFIX + secrets.token_urlsafe(32)
    return key, hash_key(key)


class KeyStore:
    def __init__(self, team_hashes: dict[str, list[str]]) -> None:
        self._by_hash = {h: team for team, hashes in team_hashes.items() for h in hashes}

    def team_for(self, presented: str | None) -> str | None:
        if not presented:
            return None
        # Lookup is by digest, so response timing depends on the hash of the
        # presented key, not on how many leading characters match a real key.
        return self._by_hash.get(hash_key(presented.strip()))
