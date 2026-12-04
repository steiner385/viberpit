"""App-wide HTTP security headers (#1410 FR-G12.13, OWASP ASVS 4.0 V14.4).

One pure-ASGI layer adds a baseline to every HTTP response the edge answers — API
JSON, errors (including the identity middleware's 401), the SPA shell and its assets:

* ``X-Content-Type-Options: nosniff`` (V14.4.4);
* framing refused, ``Content-Security-Policy: frame-ancestors 'none'`` plus the legacy
  ``X-Frame-Options: DENY`` (V14.4.7). Nothing embeds the app: the Android shell loads
  it as a top-level WebView page;
* ``Referrer-Policy: same-origin`` (V14.4.5), so session and PR URLs never leak to the
  external links the app opens.

A header the route already set wins, untouched: ``/kiosk`` ships a stricter CSP (which
also carries ``frame-ancestors 'none'``) and ``no-referrer``. HSTS is the ingress's job
(``VIBERPIT_INGRESS_HSTS``, server/auth/exposure.py): the edge itself speaks plain HTTP
on loopback.
"""
from __future__ import annotations

BASELINE: tuple[tuple[bytes, bytes], ...] = (
    (b"x-content-type-options", b"nosniff"),
    (b"x-frame-options", b"DENY"),
    (b"content-security-policy", b"frame-ancestors 'none'"),
    (b"referrer-policy", b"same-origin"),
)


class SecurityHeadersMiddleware:
    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def _send(message) -> None:
            if message["type"] == "http.response.start":
                headers = list(message.get("headers") or [])
                present = {k.lower() for k, _ in headers}
                headers.extend((k, v) for k, v in BASELINE if k not in present)
                message = {**message, "headers": headers}
            await send(message)

        await self.app(scope, receive, _send)
