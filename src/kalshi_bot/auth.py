"""Kalshi API v2 asymmetric request signing (RSA-PSS and Ed25519).

Per Kalshi API Keys documentation:
  Headers:
    - KALSHI-ACCESS-KEY: <api_key_id>
    - KALSHI-ACCESS-TIMESTAMP: <unix_timestamp_ms>
    - KALSHI-ACCESS-SIGNATURE: base64(sign(timestamp_ms + METHOD + path_without_query))

  Signature algorithm is chosen from the loaded private key type:
    - RSA: RSA-PSS with SHA-256, MGF1(SHA-256), salt_length = DIGEST_LENGTH
    - Ed25519: Ed25519 (RFC 8032) direct signature
"""

from __future__ import annotations

import base64
import time
from pathlib import Path
from typing import Union

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPrivateKey

PrivateKeyType = Union[RSAPrivateKey, Ed25519PrivateKey]


def load_private_key(path: str | Path, password: bytes | None = None) -> PrivateKeyType:
    """Load an RSA or Ed25519 PEM private key from disk."""
    pem_bytes = Path(path).read_bytes()
    return load_private_key_from_pem(pem_bytes, password=password)


def load_private_key_from_pem(pem_bytes: bytes, password: bytes | None = None) -> PrivateKeyType:
    """Parse an RSA or Ed25519 PEM private key from bytes."""
    key = serialization.load_pem_private_key(pem_bytes, password=password)
    if not isinstance(key, (RSAPrivateKey, Ed25519PrivateKey)):
        raise TypeError(f"Unsupported Kalshi private key type: {type(key).__name__}")
    return key


def strip_query_params(path: str) -> str:
    """Strip query string before signing per Kalshi API spec."""
    return path.split("?", 1)[0]


def build_pre_sign_message(timestamp_ms: str, method: str, path: str) -> str:
    """Build the canonical Kalshi pre-sign string: timestamp_ms + METHOD + path_without_query."""
    return f"{timestamp_ms}{method.upper()}{strip_query_params(path)}"


def sign_message(private_key: PrivateKeyType, message: str) -> str:
    """Sign a pre-sign string and return its base64-encoded signature."""
    raw = message.encode("utf-8")
    if isinstance(private_key, Ed25519PrivateKey):
        sig = private_key.sign(raw)
    elif isinstance(private_key, RSAPrivateKey):
        sig = private_key.sign(
            raw,
            padding.PSS(
                mgf=padding.MGF1(hashes.SHA256()),
                salt_length=padding.PSS.DIGEST_LENGTH,
            ),
            hashes.SHA256(),
        )
    else:
        raise TypeError(f"Unsupported key type: {type(private_key).__name__}")
    return base64.b64encode(sig).decode("ascii")


class KalshiSigner:
    """Generates Kalshi REST and WebSocket authentication headers."""

    def __init__(self, api_key_id: str, private_key: PrivateKeyType) -> None:
        self.api_key_id = api_key_id
        self.private_key = private_key

    @classmethod
    def from_file(
        cls, api_key_id: str, private_key_path: str | Path, password: bytes | None = None
    ) -> "KalshiSigner":
        key = load_private_key(private_key_path, password=password)
        return cls(api_key_id=api_key_id, private_key=key)

    def headers_for(
        self, method: str, path: str, *, timestamp_ms: int | None = None
    ) -> dict[str, str]:
        ts = str(timestamp_ms if timestamp_ms is not None else int(time.time() * 1000))
        msg = build_pre_sign_message(ts, method, path)
        sig = sign_message(self.private_key, msg)
        return {
            "KALSHI-ACCESS-KEY": self.api_key_id,
            "KALSHI-ACCESS-TIMESTAMP": ts,
            "KALSHI-ACCESS-SIGNATURE": sig,
        }

    def ws_headers(
        self, ws_path: str = "/trade-api/ws/v2", *, timestamp_ms: int | None = None
    ) -> dict[str, str]:
        return self.headers_for("GET", ws_path, timestamp_ms=timestamp_ms)
