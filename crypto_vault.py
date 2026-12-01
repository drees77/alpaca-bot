"""AES-256-GCM vault for IBKR OAuth tokens.

The key comes only from the VAULT_KEY environment variable (Render), never from the code.
A 32-byte AES-256 key is derived from VAULT_KEY (or, as a fallback, ENCRYPTION_KEY) with SHA-256.
Each value is sealed with a fresh 12-byte nonce; the stored string is base64(nonce + ciphertext + tag).

Never log or return the plaintext anywhere. Callers decrypt at the moment of use and drop it immediately.
"""
import base64
import hashlib
import os

from cryptography.hazmat.primitives.ciphers.aead import AESGCM


class VaultError(Exception):
    pass


def _key():
    raw = (os.environ.get("VAULT_KEY") or os.environ.get("ENCRYPTION_KEY") or "").strip()
    if not raw:
        raise VaultError("VAULT_KEY is not set")
    return hashlib.sha256(raw.encode()).digest()  # 32 bytes -> AES-256


def configured():
    return bool((os.environ.get("VAULT_KEY") or os.environ.get("ENCRYPTION_KEY") or "").strip())


def encrypt(plaintext):
    """Return base64(nonce||ciphertext||tag) for a UTF-8 string."""
    if plaintext is None:
        return None
    nonce = os.urandom(12)
    ct = AESGCM(_key()).encrypt(nonce, plaintext.encode("utf-8"), b"ibkr-oauth-v1")
    return base64.b64encode(nonce + ct).decode("ascii")


def decrypt(blob):
    """Return the plaintext string, or None if the data can't be read (wrong key / tampered)."""
    if not blob:
        return None
    try:
        data = base64.b64decode(blob)
        nonce, ct = data[:12], data[12:]
        return AESGCM(_key()).decrypt(nonce, ct, b"ibkr-oauth-v1").decode("utf-8")
    except Exception:
        return None  # never raise with key/plaintext details in the message


def _selftest():
    """Round-trip + tamper check (printed at startup; never prints secrets)."""
    try:
        os.environ.setdefault("VAULT_KEY", os.environ.get("ENCRYPTION_KEY", ""))
        if not configured():
            return "vault check: VAULT_KEY not set"
        token = base64.b64encode(os.urandom(24)).decode()
        sealed = encrypt(token)
        ok = decrypt(sealed) == token
        # wrong key must fail
        real = os.environ.get("VAULT_KEY")
        os.environ["VAULT_KEY"] = "a-different-key"
        tamper_ok = decrypt(sealed) is None
        os.environ["VAULT_KEY"] = real
        algo = "AES-256-GCM"
        return f"vault check: {algo} roundtrip={'OK' if ok else 'FAIL'} wrong-key-rejected={'OK' if tamper_ok else 'FAIL'}"
    except Exception as e:
        return f"vault check: error {type(e).__name__}"
