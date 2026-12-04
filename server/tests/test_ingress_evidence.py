"""Ingress evidence for #1410: what the SHIPPED deploy files expose, read as code.

The exposure policy (``server/auth/exposure.py``) refuses an unsafe configuration at
start-up; these tests pin the configuration the repo actually ships, so a change to the
edge unit or the nginx vhost that would widen exposure or let a client choose its
identity fails CI instead of surfacing in production.

* The edge unit binds loopback only, so the ``tailnet`` tier's bind rule holds for the
  shipped command line.
* The only shipped HTTP ingress (``viberpit-tailnet.nginx``) is a tailnet-name vhost that
  strips client-supplied identity headers and overwrites ``X-Forwarded-For``/``X-Real-IP``
  with the real peer, then proxies to that loopback bind.
* Nothing shipped turns on the ``lan`` or ``public`` tier.
"""
from __future__ import annotations

import re
import shlex
from pathlib import Path

from server.auth import exposure
from server.auth.identity import host_is_loopback

DEPLOY = Path(__file__).resolve().parents[2] / "deploy"
UNIT = DEPLOY / "viberpit.service"
VHOST = DEPLOY / "viberpit-tailnet.nginx"


def _edge_argv() -> list[str]:
    lines = [ln for ln in UNIT.read_text().splitlines() if ln.startswith("ExecStart=")]
    assert len(lines) == 1, lines
    return shlex.split(lines[0].removeprefix("ExecStart="))


def _directives(name: str) -> list[str]:
    """Every ``name ...;`` directive value in the vhost, comments stripped."""
    text = "\n".join(ln.split("#", 1)[0] for ln in VHOST.read_text().splitlines())
    return [m.strip() for m in re.findall(rf"^\s*{name}\s+([^;]+);", text, re.M)]


def test_edge_unit_binds_loopback_only():
    argv = _edge_argv()
    assert exposure._launched_by_uvicorn_cli(argv[0])
    host = exposure.bind_host(argv)
    assert host_is_loopback(host), host
    # uvicorn must not rewrite request.client from forwarded headers itself: the
    # identity module decides which hops may vouch for a peer (#3010).
    assert "--no-proxy-headers" in argv


def test_shipped_unit_satisfies_the_tailnet_bind_rule(monkeypatch):
    monkeypatch.setenv("VIBERPIT_EXPOSURE", "tailnet")
    monkeypatch.setattr("sys.argv", _edge_argv())
    rules = [rule for rule, _fix in exposure.exposure_violations()]
    assert not any("loopback" in r or "address" in r for r in rules), rules


def test_vhost_strips_client_identity_headers():
    headers = {v.split(None, 1)[0].lower(): v.split(None, 1)[1]
               for v in _directives("proxy_set_header")}
    assert headers["tailscale-user-login"] == '""'
    assert headers["x-tailscale-user-login"] == '""'


def test_vhost_overwrites_forwarded_addresses_with_the_real_peer():
    headers = {v.split(None, 1)[0].lower(): v.split(None, 1)[1]
               for v in _directives("proxy_set_header")}
    assert headers["x-forwarded-for"] == "$remote_addr"      # never $proxy_add_x_forwarded_for
    assert headers["x-real-ip"] == "$remote_addr"


def test_vhost_serves_only_a_tailnet_name_and_proxies_only_to_loopback():
    names = " ".join(_directives("server_name")).split()
    assert names and all(n.endswith(".ts.net") for n in names), names
    upstreams = _directives("proxy_pass")
    assert upstreams and all(re.fullmatch(r"http://127\.0\.0\.1:\d+", u) for u in upstreams)
    assert _directives("listen") == ["443 ssl"]               # TLS only, no plain :80


def test_nothing_shipped_enables_a_non_private_tier():
    hits = []
    for path in DEPLOY.rglob("*"):
        if path.is_file() and path.suffix != ".md":       # the runbook documents the tiers
            for line in path.read_text(errors="ignore").splitlines():
                if re.search(r"VIBERPIT_EXPOSURE\s*=\s*(lan|public)", line) \
                        and not line.lstrip().startswith("#"):
                    hits.append(f"{path.relative_to(DEPLOY)}: {line.strip()}")
    assert hits == []
