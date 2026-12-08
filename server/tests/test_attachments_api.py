"""API tests for /api/attachments (upload + serve), the single canonical surface."""
from __future__ import annotations

import base64
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).parent.parent.parent
sys.path.insert(0, str(REPO_ROOT / "src"))

from server.tests.fakes.fake_factory import fake_sdk_factory

IDENT = {"Tailscale-User-Login": "testuser@example.com"}
PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk"
    "+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==")
GIF = b"GIF89a" + b"\x00" * 20
PDF = b"%PDF-1.4\n1 0 obj\n<< /Type /Catalog >>\nendobj\n%%EOF"
TEXT = b"hello, world\n"
ZIP = b"PK\x03\x04" + b"\x00" * 26  # minimal local file header (no entries)


def _client(tmp_path, monkeypatch):
    """TestClient on a file-backed SQLite DB so out-of-request db_session() checks
    (audit row, dedup) see the same persisted state the request wrote.

    VIBERPIT_HOME stays set for the whole test (not just construction) because
    attachments_dir() reads it lazily on every request that writes a file.
    """
    from fastapi.testclient import TestClient

    from server.app import create_app
    from server.sessions.orchestrator import SessionOrchestrator
    db_url = f"sqlite+aiosqlite:///{tmp_path / 'ccswitch.db'}"
    monkeypatch.setenv("VIBERPIT_DB_URL", db_url)
    monkeypatch.setenv("VIBERPIT_HOME", str(tmp_path))
    orch = SessionOrchestrator(sdk_factory=fake_sdk_factory(), poll_interval=9999.0)
    app = create_app(orchestrator=orch)
    return TestClient(app, raise_server_exceptions=False)


def test_upload_then_serve(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)
    with client:
        r = client.post("/api/attachments", headers=IDENT,
                        files={"file": ("shot.png", PNG, "image/png")})
        assert r.status_code == 201, r.text
        body = r.json()
        assert body["mediaType"] == "image/png"
        assert body["byteSize"] == len(PNG)
        assert body["url"] == f"/api/attachments/{body['id']}"
        g = client.get(body["url"], headers=IDENT)
        assert g.status_code == 200 and g.content == PNG
        assert g.headers["content-type"].startswith("image/png")


def test_upload_oversize_413(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)
    big = PNG + b"\x00" * (10 * 1024 * 1024 + 1)
    with client:
        r = client.post("/api/attachments", headers=IDENT,
                        files={"file": ("big.png", big, "image/png")})
        assert r.status_code == 413
        assert r.json()["error"]["code"] == "too_large"


def test_upload_pdf_201(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)
    with client:
        r = client.post("/api/attachments", headers=IDENT,
                        files={"file": ("doc.pdf", PDF, "application/pdf")})
        assert r.status_code == 201, r.text
        body = r.json()
        assert body["mediaType"] == "application/pdf"
        assert body["byteSize"] == len(PDF)
        g = client.get(body["url"], headers=IDENT)
        assert g.status_code == 200 and g.content == PDF
        assert g.headers["content-type"].startswith("application/pdf")


def test_upload_text_plain_201(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)
    with client:
        r = client.post("/api/attachments", headers=IDENT,
                        files={"file": ("notes.txt", TEXT, "text/plain")})
        assert r.status_code == 201, r.text
        body = r.json()
        assert body["mediaType"] == "text/plain"
        g = client.get(body["url"], headers=IDENT)
        assert g.status_code == 200 and g.content == TEXT


def test_upload_zip_201(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)
    with client:
        r = client.post("/api/attachments", headers=IDENT,
                        files={"file": ("archive.zip", ZIP, "application/zip")})
        assert r.status_code == 201, r.text
        body = r.json()
        assert body["mediaType"] == "application/zip"
        assert body["byteSize"] == len(ZIP)
        g = client.get(body["url"], headers=IDENT)
        assert g.status_code == 200 and g.content == ZIP
        assert g.headers["content-type"].startswith("application/zip")


def test_upload_bad_type_400(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)
    with client:
        r = client.post("/api/attachments", headers=IDENT,
                        files={"file": ("x.png", b"not an image", "image/png")})
        assert r.status_code == 400
        assert r.json()["error"]["code"] == "bad_type"


def test_upload_declared_not_equal_sniffed_rejected(tmp_path, monkeypatch):
    """Declared image/png but the bytes sniff as GIF → 400 type_mismatch."""
    client = _client(tmp_path, monkeypatch)
    with client:
        r = client.post("/api/attachments", headers=IDENT,
                        files={"file": ("x.png", GIF, "image/png")})
        assert r.status_code == 400
        assert r.json()["error"]["code"] == "type_mismatch"


def test_upload_dedup_same_bytes_reuses_row_and_file(tmp_path, monkeypatch):
    """Uploading identical bytes twice yields ONE on-disk file and ONE DB row."""
    from viberpit import paths
    client = _client(tmp_path, monkeypatch)
    with client:
        r1 = client.post("/api/attachments", headers=IDENT,
                         files={"file": ("a.png", PNG, "image/png")})
        r2 = client.post("/api/attachments", headers=IDENT,
                         files={"file": ("b.png", PNG, "image/png")})
        assert r1.status_code == 201 and r2.status_code == 201
        # Same id returned — the row is reused.
        assert r1.json()["id"] == r2.json()["id"]
        # Exactly one file on disk under attachments_dir.
        files = list(paths.attachments_dir().glob("*.png"))
        assert len(files) == 1


def test_serve_unknown_404(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)
    with client:
        g = client.get("/api/attachments/does-not-exist", headers=IDENT)
        assert g.status_code == 404


def test_upload_writes_audit_row(tmp_path, monkeypatch):
    from sqlalchemy import select

    from server.db import db_session
    from server.db.models import AuditEvent
    client = _client(tmp_path, monkeypatch)
    with client:
        r = client.post("/api/attachments", headers=IDENT,
                        files={"file": ("shot.png", PNG, "image/png")})
        assert r.status_code == 201

        async def _check():
            async with db_session() as db:
                rows = (await db.execute(
                    select(AuditEvent).where(AuditEvent.type == "attachment.upload")
                )).scalars().all()
            return rows

        # Read on the app's OWN loop, not a throwaway `asyncio.run` one: both
        # share the module-level engine's pool, whose asyncio.Queue is loop-bound
        # the moment a saturated pool has to await a checkout.
        assert client.portal is not None
        rows = client.portal.call(_check)
    assert len(rows) == 1
    assert rows[0].detail["type"] == "image/png"
    # Audit detail must never carry the raw bytes.
    assert "data" not in rows[0].detail


def test_image_access_requires_authorized_identity(tmp_path, monkeypatch):
    monkeypatch.setenv("VIBERPIT_TAILNET_ALLOWLIST", "testuser@example.com")
    from functools import partial

    from server.codex.images import materialize_images
    from server.codex.schema import ImageViewItem
    from server.codex.translator import CodexEventTranslator

    source = tmp_path / "screen.png"
    source.write_bytes(PNG)
    pending = CodexEventTranslator().translate_item(
        ImageViewItem("screenshot", str(source)), turn_id="t", completed=True)[-1]
    with _client(tmp_path, monkeypatch) as client:
        materialize = partial(materialize_images, pending, session_id="s", thread_id="native")
        result = client.portal.call(materialize)
        url = result.payload["content"][0]["source"]["url"]
        source.unlink()
        replay = client.portal.call(materialize)
        assert replay.payload == result.payload
        client.cookies.clear()
        assert client.get(url).status_code == 401
        assert client.get(url, headers={"Tailscale-User-Login": "outsider@example.com"}).status_code == 401
        served = client.get(url, headers=IDENT)
        assert served.status_code == 200
        assert served.content == PNG
        assert served.headers["cache-control"] == "private"
        assert served.headers["content-disposition"] == "inline"
        assert client.get("/api/attachments/not-a-file-path", headers=IDENT).status_code == 404


# --- serve pulls a worker-held file once (fleet mode) -------------------------

class _FakeFleetSessions:
    """Stand-in for FleetOrchestrator on app.state.sessions: records every pull."""

    def __init__(self, data: bytes | None) -> None:
        self.data = data
        self.calls: list[tuple[str | None, str, str]] = []

    async def pull_attachment_bytes(self, session_id, *, sha256, media_type):
        self.calls.append((session_id, sha256, media_type))
        return self.data


class _FakeSingleHostSessions:
    """A single-host orchestrator has no pull_attachment_bytes at all."""


def _upload_png_then_drop_file(client):
    """Upload PNG, then remove the content-addressed file so the edge lacks it.
    Returns (url, path) where path is where the file WAS (and would be re-cached)."""
    from server.sessions.attachments import storage_path
    r = client.post("/api/attachments", headers=IDENT,
                    files={"file": ("shot.png", PNG, "image/png")})
    assert r.status_code == 201, r.text
    import hashlib
    path = storage_path(hashlib.sha256(PNG).hexdigest(), "image/png")
    assert path.exists()
    path.unlink()
    return r.json()["url"], path


def test_serve_pulls_a_missing_file_from_the_fleet_and_caches_it(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)
    with client:
        url, path = _upload_png_then_drop_file(client)
        fake = _FakeFleetSessions(PNG)
        client.app.state.sessions = fake

        first = client.get(url, headers=IDENT)
        assert first.status_code == 200, first.text
        assert first.content == PNG
        assert first.headers["content-type"].startswith("image/png")
        assert len(fake.calls) == 1
        session_id, sha, media_type = fake.calls[0]
        assert session_id is None  # the upload route stores unbound rows
        assert sha == path.stem and media_type == "image/png"
        # Cached on the edge now ...
        assert path.exists() and path.read_bytes() == PNG
        # ... so the second GET is served locally without another pull.
        second = client.get(url, headers=IDENT)
        assert second.status_code == 200 and second.content == PNG
        assert len(fake.calls) == 1


def test_serve_404s_when_no_host_has_the_bytes(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)
    with client:
        url, path = _upload_png_then_drop_file(client)
        fake = _FakeFleetSessions(None)
        client.app.state.sessions = fake

        g = client.get(url, headers=IDENT)
        assert g.status_code == 404
        assert g.json()["detail"] == {"code": "not_found",
                                      "message": "attachment file missing"}
        assert len(fake.calls) == 1
        assert not path.exists()


def test_serve_refuses_a_pulled_blob_whose_sha_does_not_match(tmp_path, monkeypatch, caplog):
    import logging

    client = _client(tmp_path, monkeypatch)
    with client:
        url, path = _upload_png_then_drop_file(client)
        fake = _FakeFleetSessions(b"tampered")
        client.app.state.sessions = fake

        with caplog.at_level(logging.INFO, logger="server.api.attachments"):
            g = client.get(url, headers=IDENT)
        assert g.status_code == 502, g.text
        assert g.json()["detail"]["code"] == "attachment_corrupt"
        assert len(fake.calls) == 1
        # Nothing is written for a blob that failed verification.
        assert not path.exists()
    # The transport already logged the one WARNING for a corrupt copy; the serve path
    # must not add a second WARNING site (auto-error double-filing).
    refused = [r for r in caplog.records if "attachments.pull_refused" in r.getMessage()]
    assert len(refused) == 1 and refused[0].levelno == logging.INFO
    assert not [r for r in caplog.records
                if r.name == "server.api.attachments" and r.levelno >= logging.WARNING]


def test_serve_single_host_is_unchanged(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)
    with client:
        url, path = _upload_png_then_drop_file(client)
        client.app.state.sessions = _FakeSingleHostSessions()

        g = client.get(url, headers=IDENT)
        assert g.status_code == 404
        assert g.json()["detail"] == {"code": "not_found",
                                      "message": "attachment file missing"}
        assert not path.exists()
