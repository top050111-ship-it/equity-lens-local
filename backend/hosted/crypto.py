"""Application-level encryption for stored hosted data (stage 4).

AES-256-GCM with a small keyring: one active key encrypts new
writes, retired keys stay available for decryption until every row
has been re-encrypted (``hosted.worker reencrypt``). Keys live only
in platform secret settings, never in the repo, the database, logs
or API responses.

Honest limits, also stated in the terms and runbook:
- This protects stored rows against a database/backup leak. It does
  NOT make the service operator-blind: the running API/worker hold
  the keys and decrypt in memory to serve requests, so the operator
  who controls the deployment can still technically read data.
- If every copy of a key is lost, rows encrypted with it are
  unrecoverable by design. There is no escrow and no back door;
  reads then fail closed (503) instead of returning garbage.

Stored form for a JSON field is a one-key wrapper object,
``{"__enc__": "v1:<key_id>:<nonce_b64>:<ciphertext_b64>"}``, so a
legacy plaintext row and an encrypted row are distinguishable in
place and migration/rollback need no schema change. The owner id
and field name are bound as GCM associated data: a ciphertext
copied into another account's row (or another field) will not
decrypt.
"""
from __future__ import annotations

import base64
import json
import os
import re

KEY_ID = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
WRAPPER = "__enc__"


class DecryptionError(Exception):
    """Ciphertext cannot be opened (wrong/lost key, tampering, AAD)."""


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _unb64(value: str) -> bytes:
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def parse_keyring(spec: str) -> dict[str, bytes]:
    """Parse ``id:base64key,id2:base64key`` (32-byte keys only)."""
    keys = {}
    for part in spec.split(","):
        part = part.strip()
        if not part:
            continue
        key_id, separator, encoded = part.partition(":")
        if not separator or not KEY_ID.fullmatch(key_id):
            raise ValueError("invalid encryption key id")
        try:
            raw = _unb64(encoded.strip())
        except Exception:
            raise ValueError("invalid encryption key material") from None
        if len(raw) != 32:
            raise ValueError("encryption keys must be 32 bytes")
        if key_id in keys:
            raise ValueError("duplicate encryption key id")
        keys[key_id] = raw
    return keys


def generate_key() -> str:
    """One fresh 32-byte key, base64url, for the operator runbook."""
    return _b64(os.urandom(32))


class Keyring:
    """Active-key encryption, any-key decryption. Empty = disabled."""

    def __init__(self, keys: dict[str, bytes] | None = None,
                 active_id: str = ""):
        self._keys = dict(keys or {})
        for key_id, raw in self._keys.items():
            if not KEY_ID.fullmatch(key_id) or len(raw) != 32:
                raise ValueError("invalid encryption keyring")
        if self._keys and active_id not in self._keys:
            raise ValueError("active encryption key is not in the keyring")
        self.active_id = active_id if self._keys else ""

    def __repr__(self):  # never leak key material into logs/reprs
        return f"Keyring(ids={sorted(self._keys)}, active={self.active_id!r})"

    @property
    def enabled(self) -> bool:
        return bool(self._keys)

    @property
    def key_ids(self) -> tuple[str, ...]:
        return tuple(sorted(self._keys))

    def _cipher(self, key_id: str):
        try:
            from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        except Exception:
            # No crypto library, no silent plaintext fallback.
            raise DecryptionError("crypto_unavailable") from None
        return AESGCM(self._keys[key_id])

    @staticmethod
    def _aad(owner_id: str, field: str) -> bytes:
        return f"equity-lens:v1:{field}:{owner_id}".encode("utf-8")

    def encrypt_text(self, owner_id: str, field: str, plaintext: str) -> str:
        if not self.enabled:
            raise DecryptionError("encryption_not_configured")
        nonce = os.urandom(12)
        ciphertext = self._cipher(self.active_id).encrypt(
            nonce, plaintext.encode("utf-8"), self._aad(owner_id, field))
        return f"v1:{self.active_id}:{_b64(nonce)}:{_b64(ciphertext)}"

    def decrypt_text(self, owner_id: str, field: str, stored: str) -> str:
        parts = stored.split(":") if isinstance(stored, str) else []
        if len(parts) != 4 or parts[0] != "v1" or parts[1] not in self._keys:
            # Unknown version or a key we no longer hold: fail
            # closed. The caller surfaces data_unavailable; the
            # row itself is left untouched for key recovery.
            raise DecryptionError("decryption_failed")
        try:
            nonce, ciphertext = _unb64(parts[2]), _unb64(parts[3])
            raw = self._cipher(parts[1]).decrypt(
                nonce, ciphertext, self._aad(owner_id, field))
        except DecryptionError:
            raise
        except Exception:
            raise DecryptionError("decryption_failed") from None
        return raw.decode("utf-8")

    def key_id_of(self, stored) -> str | None:
        """Key id of an encrypted wrapper/text, else None (plaintext)."""
        text = stored.get(WRAPPER) if isinstance(stored, dict) else stored
        if isinstance(text, str) and text.startswith("v1:"):
            parts = text.split(":")
            if len(parts) == 4:
                return parts[1]
        return None

    def classify(self, stored) -> tuple[str, str | None]:
        """Shape-check one stored field without decrypting it.

        Returns ``(status, key_id)`` where status is ``plaintext``
        (no wrapper), ``encrypted`` (well-formed v1 wrapper whose
        key id is in this keyring, nonce is 12 bytes and the
        ciphertext carries at least a GCM tag), ``unknown_key``
        (well-formed shape, but the key id is not held here --
        a retired/lost key or encryption switched off over
        encrypted rows), or ``invalid`` (wrapper-shaped but
        malformed: wrong version, bad key id, non-canonical
        base64url, wrong nonce size, truncated ciphertext).
        Inventory and the terms state use this so a malformed or
        undecryptable row can never be counted as encrypted.
        Decryptability itself (AAD/tag) is only proven by
        decrypting; classify is the shape gate before that.
        """
        if isinstance(stored, dict) and set(stored) == {WRAPPER}:
            text = stored[WRAPPER]
        elif isinstance(stored, str) and stored.startswith("v1:"):
            text = stored
        else:
            return "plaintext", None
        if not isinstance(text, str):
            return "invalid", None
        parts = text.split(":")
        if len(parts) != 4 or parts[0] != "v1" \
                or not KEY_ID.fullmatch(parts[1]):
            return "invalid", None
        try:
            nonce, ciphertext = _unb64(parts[2]), _unb64(parts[3])
        except Exception:
            return "invalid", None
        # Canonical base64url only (the form encrypt_text writes):
        # padding or stray characters mean the row was not written
        # by this code, however decodable it looks.
        if _b64(nonce) != parts[2] or _b64(ciphertext) != parts[3] \
                or len(nonce) != 12 or len(ciphertext) < 17:
            return "invalid", None
        if parts[1] not in self._keys:
            return "unknown_key", parts[1]
        return "encrypted", parts[1]

    def encrypt_json(self, owner_id: str, field: str, value):
        """Encrypt a JSON value; plaintext passthrough when disabled.

        ``None`` stays ``None`` (nullable columns keep their
        meaning). When keys are configured the result is always a
        wrapper, so enabling encryption never leaves a new write in
        plaintext by accident.
        """
        if value is None or not self.enabled:
            return value
        text = json.dumps(value, ensure_ascii=False, allow_nan=False,
                          separators=(",", ":"), sort_keys=True)
        return {WRAPPER: self.encrypt_text(owner_id, field, text)}

    def decrypt_json(self, owner_id: str, field: str, value):
        """Inverse of encrypt_json; legacy plaintext passes through.

        Passthrough is a migration bridge, not a steady state:
        callers surface remaining plaintext rows (terms wording,
        admin inventory/alert, startup log) until reencrypt has
        converted them, so the disclosure never claims encryption
        that has not happened yet. The field argument may carry a
        row binding ("snapshot:<report-id>") so a ciphertext
        copied into another row of the same owner/field also
        fails; see Store.encode_field.
        """
        if value is None:
            return None
        if isinstance(value, dict) and set(value) == {WRAPPER}:
            text = self.decrypt_text(owner_id, field, value[WRAPPER])
            try:
                return json.loads(text)
            except Exception:
                raise DecryptionError("decryption_failed") from None
        return value

    def needs_reencrypt(self, stored) -> bool:
        """True for plaintext rows and rows on a retired key."""
        if stored is None or not self.enabled:
            return False
        return self.key_id_of(stored) != self.active_id
