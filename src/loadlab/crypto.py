"""Encrypt values the way the backend does, so the driver can write Redis secrets nva and the bridge accept.

A copy of `encrypt` from netra-voice-subsystems (`netra-bridge/src/bridge/config/crypto.py`, itself the counterpart
of the backend's `encryption.util.ts`): AES-256-CBC over `JSON.stringify(value)`, written `ivHex:cipherHex`.
`tests/test_crypto.py` round-trips it through the bridge's own `decrypt`, so a format change there fails here.
"""

from __future__ import annotations

import json
import os

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

KEY_HEX_LENGTH = 64
BLOCK_SIZE = 16


def encrypt(value: str, key_hex: str) -> str:
    if not key_hex or len(key_hex) != KEY_HEX_LENGTH:
        raise ValueError(f"COMMON_ENCRYPTION_KEY must be {KEY_HEX_LENGTH} hex characters")
    iv = os.urandom(BLOCK_SIZE)
    plaintext = json.dumps(value).encode("utf-8")
    pad = BLOCK_SIZE - (len(plaintext) % BLOCK_SIZE)
    encryptor = Cipher(algorithms.AES(bytes.fromhex(key_hex)), modes.CBC(iv)).encryptor()
    body = encryptor.update(plaintext + bytes([pad]) * pad) + encryptor.finalize()
    return f"{iv.hex()}:{body.hex()}"
