import asyncio, base64, hashlib
import pytest
from server.ipc.attachments_rpc import register_attachments
from server.sessions import attachments as A

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16
SHA = hashlib.sha256(PNG).hexdigest()

class _App:
    class state: rpc: dict = {}

@pytest.fixture
def app(tmp_path, monkeypatch):
    monkeypatch.setenv("VIBERPIT_HOME", str(tmp_path))
    a = _App(); a.state.rpc = {}; register_attachments(a); return a

def test_put_lands_a_verified_blob_once(app):
    put = app.state.rpc["attachment_put"]
    p = {"sha256": SHA, "media_type": "image/png", "data_b64": base64.b64encode(PNG).decode()}
    assert asyncio.run(put(p)) == {"stored": True}
    assert A.storage_path(SHA, "image/png").read_bytes() == PNG
    assert asyncio.run(put(p)) == {"stored": False}

@pytest.mark.parametrize("bad,code", [
    ({"sha256": "0" * 64}, "attachment_sha_mismatch"),
    ({"media_type": "image/jpeg"}, "attachment_type_mismatch"),
    ({"data_b64": "@@@"}, "attachment_bad_name"),
])
def test_put_refuses_with_a_typed_error_and_writes_nothing(app, bad, code):
    put = app.state.rpc["attachment_put"]
    p = {"sha256": SHA, "media_type": "image/png", "data_b64": base64.b64encode(PNG).decode(), **bad}
    with pytest.raises(A.AttachmentRefused) as ei:
        asyncio.run(put(p))
    assert ei.value.code == code and ei.value.error_data == {"code": code}
    d = A.paths.attachments_dir()
    assert not d.exists() or not any(d.glob("*"))

def test_bytes_returns_the_local_file_or_none(app):
    get = app.state.rpc["attachment_bytes"]
    assert asyncio.run(get({"sha256": SHA, "media_type": "image/png"})) is None
    A.write_content(PNG, "image/png", sha256=SHA)
    assert base64.b64decode(asyncio.run(get({"sha256": SHA, "media_type": "image/png"}))["data_b64"]) == PNG

def test_bytes_never_builds_a_path_from_a_non_sha(app):
    get = app.state.rpc["attachment_bytes"]
    with pytest.raises(A.AttachmentRefused):
        asyncio.run(get({"sha256": "../../etc/passwd", "media_type": "image/png"}))
    with pytest.raises(A.AttachmentRefused):
        asyncio.run(get({"sha256": SHA, "media_type": "../x"}))

def test_has_reports_whether_the_local_file_exists(app):
    has = app.state.rpc["attachment_has"]
    assert asyncio.run(has({"sha256": SHA, "media_type": "image/png"})) == {"present": False}
    A.write_content(PNG, "image/png", sha256=SHA)
    assert asyncio.run(has({"sha256": SHA, "media_type": "image/png"})) == {"present": True}
    A.storage_path(SHA, "image/png").unlink()   # the sweep or delete_for_session ran
    assert asyncio.run(has({"sha256": SHA, "media_type": "image/png"})) == {"present": False}

@pytest.mark.parametrize("p", [
    {"sha256": "../../etc/passwd", "media_type": "image/png"},
    {"sha256": SHA, "media_type": "../x"},
    {"sha256": 12, "media_type": "image/png"},
    {"media_type": "image/png"},
])
def test_has_rejects_bad_input_before_any_path_is_built(app, monkeypatch, p):
    has = app.state.rpc["attachment_has"]

    def no_path(*_a, **_k):
        raise AssertionError("storage_path must not be reached with unvalidated input")
    monkeypatch.setattr(A, "storage_path", no_path)
    with pytest.raises(A.AttachmentRefused) as ei:
        asyncio.run(has(p))
    assert ei.value.code == "attachment_bad_name"
