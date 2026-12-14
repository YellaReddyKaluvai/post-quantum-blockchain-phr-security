import base64, secrets
from Crypto.Cipher import AES
from Crypto.Util.Padding import unpad


def get_encryption_key(key_text: str | None = None) -> bytes:
    """The AES-256 key: ``key_text`` if given (key rotation), else ENCRYPTION_KEY."""
    key = (key_text).encode("utf-8")
    # ensure it's 32 bytes for AES-256
    if len(key) < 32:
        key = key.ljust(32, b"0")
    elif len(key) > 32:
        key = key[:32]
    return key


class ColumnIntegrityError(ValueError):
    """An encrypted column could not be authenticated/decrypted."""


def encrypt_data(data: str, key_text: str | None = None) -> str:
    if not data:
        return data
    cipher = AES.new(
        get_encryption_key(key_text), AES.MODE_GCM, nonce=secrets.token_bytes(12)
    )
    cipher.update(b"QuantumCare:column:v2")
    ciphertext, tag = cipher.encrypt_and_digest(data.encode("utf-8"))
    return "gcm2:" + ":".join(
        base64.b64encode(x).decode("ascii") for x in (cipher.nonce, ciphertext, tag)
    )


def looks_encrypted(data: str | None) -> bool:
    if not data:
        return False
    if data.startswith("gcm2:"):
        return True  # malformed versioned ciphertext must fail, never become plaintext
    if data.count(":") != 1:
        return False
    try:
        iv, ct = (base64.b64decode(x, validate=True) for x in data.split(":"))
        return len(iv) == 16 and bool(ct) and len(ct) % 16 == 0
    except Exception:
        return False


def decrypt_data_strict(data: str, key_text: str | None = None) -> str:
    """Read authenticated v2 or legacy CBC; new writes always use v2.

    CBC compatibility is only for migration. It cannot authenticate old rows.
    """
    if not looks_encrypted(data):
        raise ColumnIntegrityError("Not a recognized encrypted column")
    try:
        key = get_encryption_key(key_text)
        if data.startswith("gcm2:"):
            _, nonce, ct, tag = data.split(":")
            cipher = AES.new(
                key, AES.MODE_GCM, nonce=base64.b64decode(nonce, validate=True)
            )
            cipher.update(b"QuantumCare:column:v2")
            return cipher.decrypt_and_verify(
                base64.b64decode(ct, validate=True),
                base64.b64decode(tag, validate=True),
            ).decode("utf-8")
        iv, ct = (base64.b64decode(x, validate=True) for x in data.split(":"))
        return unpad(AES.new(key, AES.MODE_CBC, iv).decrypt(ct), AES.block_size).decode(
            "utf-8"
        )
    except Exception as exc:
        raise ColumnIntegrityError(
            "Encrypted column failed integrity/decryption checks"
        ) from exc
