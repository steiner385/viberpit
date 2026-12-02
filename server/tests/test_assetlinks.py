"""GET /.well-known/assetlinks.json — public, JSON, not shadowed by the SPA mount."""
from fastapi.testclient import TestClient

from server.app import create_app

PATH = "/.well-known/assetlinks.json"
FP_A = "AA:BB:CC:DD:EE:FF:00:11:22:33:44:55:66:77:88:99:AA:BB:CC:DD:EE:FF:00:11:22:33:44:55:66:77:88:99"
FP_B = "11:22:33:44:55:66:77:88:99:AA:BB:CC:DD:EE:FF:00:11:22:33:44:55:66:77:88:99:AA:BB:CC:DD:EE:FF:00"


def _client(monkeypatch, tmp_path=None, fingerprints=None, dist=False):
    monkeypatch.setenv("VIBERPIT_DEV", "1")
    if fingerprints is not None:
        monkeypatch.setenv("VIBERPIT_ANDROID_CERT_SHA256", fingerprints)
    else:
        monkeypatch.delenv("VIBERPIT_ANDROID_CERT_SHA256", raising=False)
    if dist:
        d = tmp_path / "dist"
        d.mkdir()
        (d / "index.html").write_text("<!doctype html><title>spa</title>")
        import server.app as app_mod
        monkeypatch.setattr(app_mod, "mount_spa",
                            lambda app, _p: __import__("server.spa", fromlist=["x"]).mount_spa(app, d))
    return TestClient(create_app())


def test_assetlinks_unauthenticated_200(monkeypatch):
    r = _client(monkeypatch, fingerprints=FP_A).get(PATH)  # no identity header
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("application/json")
    stmt = r.json()[0]
    assert stmt["relation"] == ["delegate_permission/common.get_login_creds",
                                "delegate_permission/common.handle_all_urls"]
    assert stmt["target"]["namespace"] == "android_app"
    assert stmt["target"]["package_name"] == "com.viberpit.android"


def test_assetlinks_lists_configured_fingerprints(monkeypatch):
    r = _client(monkeypatch, fingerprints=f" {FP_A} , {FP_B} ").get(PATH)
    assert r.json()[0]["target"]["sha256_cert_fingerprints"] == [FP_A, FP_B]


def test_assetlinks_empty_when_unconfigured(monkeypatch):
    assert _client(monkeypatch).get(PATH).json() == []


def test_assetlinks_not_shadowed_by_spa(monkeypatch, tmp_path):
    client = _client(monkeypatch, tmp_path, fingerprints=FP_A, dist=True)
    assert client.get("/some/deep/link", headers={"Tailscale-User-Login": "testuser@example.com"}).text.startswith("<!doctype html>")  # mount is live
    r = client.get(PATH)
    assert r.headers["content-type"].startswith("application/json")
    assert r.json()[0]["target"]["sha256_cert_fingerprints"] == [FP_A]


def test_only_exact_path_is_exempt(monkeypatch):
    client = _client(monkeypatch, fingerprints=FP_A)
    assert client.get("/.well-known/other.json").status_code == 401
    assert client.get(PATH + "/x").status_code == 401
