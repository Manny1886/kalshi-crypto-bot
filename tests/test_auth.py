"""Unit tests for Kalshi RSA-PSS and Ed25519 request signing."""

import base64

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ed25519, padding, rsa

from kalshi_bot.auth import (
    KalshiSigner,
    build_pre_sign_message,
    load_private_key,
    strip_query_params,
)


def test_strip_query_params_and_presign_message():
    assert strip_query_params("/trade-api/v2/portfolio/orders?limit=5&status=open") == "/trade-api/v2/portfolio/orders"
    msg = build_pre_sign_message("1700000000000", "get", "/trade-api/v2/markets?status=open")
    assert msg == "1700000000000GET/trade-api/v2/markets"


def test_rsa_pss_signing_verifies_with_public_key(tmp_path):
    priv = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = priv.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    key_file = tmp_path / "kalshi_rsa.pem"
    key_file.write_bytes(pem)

    signer = KalshiSigner.from_file("test-key-id", key_file)
    ts = 1766000000123
    path = "/trade-api/v2/portfolio/orders?limit=10"
    headers = signer.headers_for("POST", path, timestamp_ms=ts)

    assert headers["KALSHI-ACCESS-KEY"] == "test-key-id"
    assert headers["KALSHI-ACCESS-TIMESTAMP"] == str(ts)

    sig_bytes = base64.b64decode(headers["KALSHI-ACCESS-SIGNATURE"])
    expected_msg = f"{ts}POST/trade-api/v2/portfolio/orders".encode("utf-8")
    # Raises InvalidSignature if anything is wrong
    priv.public_key().verify(
        sig_bytes,
        expected_msg,
        padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=padding.PSS.DIGEST_LENGTH),
        hashes.SHA256(),
    )


def test_ed25519_signing_and_ws_headers(tmp_path):
    priv = ed25519.Ed25519PrivateKey.generate()
    pem = priv.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    key_file = tmp_path / "kalshi_ed25519.pem"
    key_file.write_bytes(pem)

    loaded = load_private_key(key_file)
    signer = KalshiSigner("ed-key-id", loaded)
    headers = signer.ws_headers("/trade-api/ws/v2", timestamp_ms=1766000000999)

    sig_bytes = base64.b64decode(headers["KALSHI-ACCESS-SIGNATURE"])
    priv.public_key().verify(sig_bytes, b"1766000000999GET/trade-api/ws/v2")
