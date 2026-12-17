"""Human client credentials — the two-hash scheme.

Clients (web, Android, CLI tools acting as a user) hold the real
password; on the wire they send ``client_credential()`` — H1, a
salted-by-context SHA-256 — inside the password slot of Basic auth or
``?user=&password=`` query params. Servers never see the plaintext:
they forward H1 to the daemon's ``POST /clients/verify``, which
checks ``scrypt(H1)`` (H2) against the ``clients:`` registry section.
Neither H2 in the registry nor a server-side leak reveals the real
password or produces a reusable secret on its own — H1 is still the
on-wire credential and must be protected as such.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets

# Domain separator for the client-side hash: the realm + scheme
# version so H1 is never a bare SHA-256 of the user's password (no
# rainbow-table lookup, no reuse of the same hash across services,
# and the scheme can rotate as :2, :3, …). The realm moved with the
# product rename (was "blue-secretary:1") — every stored H2 embeds
# it, so clients minted under the old realm must re-authenticate
# (re-enter the password; H1s are not portable).
CREDENTIAL_CONTEXT = "blue-director:1"

_SCRYPT_N, _SCRYPT_R, _SCRYPT_P = 2**14, 8, 1
_SCRYPT_MAXMEM = 64 * 1024 * 1024
_FMT = "scrypt"


def client_credential(user: str, password: str) -> str:
    """H1 — what a client sends in place of its password."""
    return hashlib.sha256(
        f"{CREDENTIAL_CONTEXT}:{user}:{password}".encode()
    ).hexdigest()


def hash_credential(credential: str) -> str:
    """H2 — the stored form of a client credential (random salt)."""
    salt = secrets.token_bytes(16)
    dk = hashlib.scrypt(
        credential.encode(),
        salt=salt,
        n=_SCRYPT_N,
        r=_SCRYPT_R,
        p=_SCRYPT_P,
        maxmem=_SCRYPT_MAXMEM,
    )
    return f"{_FMT}${_SCRYPT_N}${_SCRYPT_R}${_SCRYPT_P}${base64.b64encode(salt).decode()}${base64.b64encode(dk).decode()}"


def verify_credential(stored: str, credential: str) -> bool:
    """Constant-time check of a presented credential (H1) against the
    stored hash (H2). False on malformed entries."""
    try:
        fmt, n, r, p, salt_b64, dk_b64 = stored.split("$")
        if fmt != _FMT:
            return False
        salt = base64.b64decode(salt_b64)
        want = base64.b64decode(dk_b64)
        got = hashlib.scrypt(
            credential.encode(),
            salt=salt,
            n=int(n),
            r=int(r),
            p=int(p),
            maxmem=_SCRYPT_MAXMEM,
        )
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(got, want)
