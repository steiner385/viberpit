# server/tests/test_push_device_roundtrip.py
"""Android Plan 2 Task 6: the server half of the UnifiedPush path, without a phone.

The server's real ``_send_one`` -> ``pywebpush.webpush`` call encrypts a structured
payload (RFC 8291 aes128gcm) to a subscription's p256dh/auth. Here the "device" is a
locally generated P-256 keypair + 16-byte auth secret; the body the push service would
receive is decrypted with the same ``http_ece`` primitive the connector side uses, and
every field must round-trip. No network: a recording session replaces ``requests``.
"""
from __future__ import annotations

import base64
import json

import http_ece
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from pywebpush import webpush

from server.sessions import push as push_mod


def _b64u(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


class _RecordingSession:
    def __init__(self) -> None:
        self.calls: list[dict] = []

    def post(self, endpoint, **kwargs):
        self.calls.append({"endpoint": endpoint, **kwargs})

        class _Resp:
            status_code = 201
            text = ""
            headers: dict = {}

        return _Resp()


def test_structured_payload_roundtrips_through_webpush_encryption(monkeypatch):
    device_key = ec.generate_private_key(ec.SECP256R1())
    auth_secret = b"\x07" * 16
    public = device_key.public_key().public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
    sub_info = {"endpoint": "https://push.example.invalid/up/abc",
                "keys": {"p256dh": _b64u(public), "auth": _b64u(auth_secret)}}

    # pywebpush's Vapid.from_string takes a base64url DER key (not the PEM that
    # generate_vapid_keys emits), so sign with that form here.
    vapid_der = ec.generate_private_key(ec.SECP256R1()).private_bytes(
        serialization.Encoding.DER, serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption())
    monkeypatch.setattr(push_mod.config, "VAPID_PRIVATE_KEY", _b64u(vapid_der))
    monkeypatch.setattr(push_mod.config, "VAPID_SUBJECT", "mailto:test@example.invalid")

    payload = push_mod._webpush_payload(
        "Permission needed", "Run: pytest -q" + "x" * 400, "/sessions/s1",
        push_mod._structured_fields(
            "permission_needed", "s1", {"permId": "p9", "toolName": "Bash"}))
    session = _RecordingSession()

    # Exactly the call the server makes (_send_one), with the HTTP post recorded.
    status = push_mod._send_one(
        sub_info, json.dumps(payload),
        sender=lambda **kw: webpush(**kw, requests_session=session))
    assert status == 201

    (call,) = session.calls
    assert call["headers"]["content-encoding"] == "aes128gcm"
    assert call["headers"]["authorization"].startswith("vapid ")
    plaintext = http_ece.decrypt(
        call["data"], private_key=device_key, auth_secret=auth_secret)
    decoded = json.loads(plaintext)

    assert decoded == payload
    assert decoded["kind"] == "permission_needed"
    assert decoded["sessionId"] == "s1"
    assert decoded["tag"] == "perm:p9"
    assert decoded["permId"] == "p9"
    assert decoded["url"] == "/sessions/s1"
    assert len(decoded["body"]) <= push_mod.PUSH_BODY_MAX == 140
