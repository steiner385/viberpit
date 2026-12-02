"""VAPID keypair generation for self-hosted Web Push."""
from __future__ import annotations

import base64

from cryptography.hazmat.primitives import serialization
from py_vapid import Vapid01

from server import hostpaths
from server.sessions.push import generate_vapid_keys, keygen_env_lines


def _b64url_decode(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def test_generate_vapid_keys_shapes():
    private_key, app_server_key = generate_vapid_keys()
    # The raw 32-byte P-256 scalar, unpadded base64url: the form py_vapid's
    # from_string (what pywebpush signs with) takes. A PEM key is rejected there.
    assert len(_b64url_decode(private_key)) == 32
    assert "=" not in private_key and "\n" not in private_key
    raw = _b64url_decode(app_server_key)
    # Uncompressed P-256 point: 65 bytes, leading 0x04.
    assert len(raw) == 65
    assert raw[0] == 0x04
    assert "=" not in app_server_key  # base64url, unpadded (browser applicationServerKey)


def test_the_private_key_loads_in_py_vapid_and_matches_the_public_key():
    private_key, app_server_key = generate_vapid_keys()
    vapid = Vapid01.from_string(private_key)
    point = vapid.public_key.public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
    assert _b64url_decode(app_server_key) == point


def test_generate_vapid_keys_unique():
    assert generate_vapid_keys()[0] != generate_vapid_keys()[0]


def test_keygen_prints_plain_env_lines():
    lines = keygen_env_lines()
    assert lines[0].startswith("#") and str(hostpaths.ENV_FILE) in lines[0]
    priv = [ln for ln in lines if ln.startswith("VIBERPIT_VAPID_PRIVATE_KEY=")]
    pub = [ln for ln in lines if ln.startswith("VIBERPIT_VAPID_PUBLIC_KEY=")]
    assert len(priv) == len(pub) == 1
    value = priv[0].split("=", 1)[1]
    # A bare value an env file takes as-is: no Python repr quoting, no newlines.
    assert value and "'" not in value and '"' not in value
    Vapid01.from_string(value)
