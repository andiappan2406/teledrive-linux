"""Client-side AES-256-GCM encryption and SHA-256 integrity helpers.

Each chunk is encrypted independently with a fresh 12-byte random nonce and
versioned header so future versions remain backwards-compatible and files can
be decrypted chunk-by-chunk for streaming playback.
"""

from __future__ import annotations

import base64
import hashlib
import os
import secrets
import struct

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.scrypt import Scrypt

MAGIC = b"TDV1"  # 4-byte format header: TeleDrive v1
NONCE_LEN = 12
HEADER_LEN = len(MAGIC) + NONCE_LEN


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def generate_salt_b64() -> str:
    return base64.urlsafe_b64encode(os.urandom(32)).decode("ascii")


def generate_recovery_key_b64() -> str:
    """Generate a random 256-bit key users can back up safely."""
    return base64.urlsafe_b64encode(secrets.token_bytes(32)).decode("ascii")


def derive_key(passphrase: str, salt_b64: str) -> bytes:
    """Derive a 256-bit AES key from a passphrase using scrypt."""
    salt = base64.urlsafe_b64decode(salt_b64.encode("ascii"))
    kdf = Scrypt(salt=salt, length=32, n=2**14, r=8, p=1)
    return kdf.derive(passphrase.encode("utf-8"))


def encrypt_chunk(plaintext: bytes, key: bytes, aad: bytes = b"") -> bytes:
    nonce = os.urandom(NONCE_LEN)
    aes = AESGCM(key)
    ciphertext = aes.encrypt(nonce, plaintext, aad or None)
    return MAGIC + nonce + ciphertext


def decrypt_chunk(blob: bytes, key: bytes, aad: bytes = b"") -> bytes:
    if len(blob) < HEADER_LEN + 16 or blob[:4] != MAGIC:
        raise ValueError("Invalid encrypted chunk header (corrupt or wrong format).")
    nonce = blob[4:HEADER_LEN]
    ciphertext = blob[HEADER_LEN:]
    aes = AESGCM(key)
    return aes.decrypt(nonce, ciphertext, aad or None)


def pack_metadata_aad(file_id: str, chunk_index: int) -> bytes:
    """Bind each encrypted chunk to its file_id and index to prevent swap attacks."""
    return file_id.encode("utf-8") + struct.pack(">I", chunk_index)
