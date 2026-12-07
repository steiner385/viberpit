"""McpViewStore: the runner-side cache of the MCP store's public view (#3287)."""
import os

import pytest

from viberpit.mcp_view_store import McpViewStore


def test_sync_persists_and_reloads(tmp_path):
    store = McpViewStore(tmp_path)
    assert store.bundles() is None
    assert store.sync({"k1": {"serverName": "aws", "accessToken": "at", "expiresAt": 5}}, ["old"]) == frozenset({"k1", "old"})
    assert McpViewStore(tmp_path).bundles() == {"k1": {"serverName": "aws", "accessToken": "at", "expiresAt": 5}}
    assert McpViewStore(tmp_path).drop_keys() == frozenset({"old"})
    assert oct(os.stat(tmp_path / "mcp-view.json").st_mode & 0o777) == "0o600"


def test_sync_strips_refresh_token(tmp_path):
    store = McpViewStore(tmp_path)
    store.sync({"k1": {"accessToken": "at", "refreshToken": "rt"}})
    assert store.bundles() == {"k1": {"accessToken": "at"}}
    assert "rt" not in (tmp_path / "mcp-view.json").read_text()


def test_sync_writes_only_on_change(tmp_path):
    store = McpViewStore(tmp_path)
    assert store.sync({"k1": {"accessToken": "a"}})
    mtime = (tmp_path / "mcp-view.json").stat().st_mtime_ns
    assert not store.sync({"k1": {"accessToken": "a"}})
    assert (tmp_path / "mcp-view.json").stat().st_mtime_ns == mtime


def test_sync_returns_the_changed_keys(tmp_path):
    store = McpViewStore(tmp_path)
    two = {"k1": {"accessToken": "a"}, "k2": {"accessToken": "b"}}
    assert store.sync(two) == frozenset({"k1", "k2"})
    assert store.sync(two) == frozenset()
    assert store.sync({**two, "k2": {"accessToken": "c"}}) == frozenset({"k2"})
    assert store.sync({**two, "k2": {"accessToken": "c"}}, ["k1"]) == frozenset({"k1"})


def test_non_dict_bundles_are_ignored(tmp_path):
    store = McpViewStore(tmp_path)
    store.sync({"k1": "junk", "k2": {"accessToken": "a"}})
    assert store.bundles() == {"k2": {"accessToken": "a"}}


def test_bundles_returns_a_copy(tmp_path):
    store = McpViewStore(tmp_path)
    store.sync({"k1": {"accessToken": "a"}})
    store.bundles()["k1"]["accessToken"] = "x"
    assert store.bundles()["k1"]["accessToken"] == "a"


def test_torn_cache_file_loads_as_never_synced(tmp_path):
    (tmp_path / "mcp-view.json").write_text("{not json")
    store = McpViewStore(tmp_path)
    assert store.bundles() is None
    assert store.drop_keys() == frozenset()


def test_failed_write_leaves_memory_behind_so_the_next_push_retries(tmp_path, monkeypatch):
    store = McpViewStore(tmp_path)
    store.sync({"k1": {"accessToken": "a"}})

    def boom(*a, **k):
        raise OSError("disk full")
    monkeypatch.setattr("os.replace", boom)
    with pytest.raises(OSError):
        store.sync({"k1": {"accessToken": "b"}})
    assert store.bundles() == {"k1": {"accessToken": "a"}}
    monkeypatch.undo()
    assert store.sync({"k1": {"accessToken": "b"}}) == frozenset({"k1"})
    assert McpViewStore(tmp_path).bundles() == {"k1": {"accessToken": "b"}}


def test_load_strips_a_refresh_token_from_the_cache_file(tmp_path):
    (tmp_path / "mcp-view.json").write_text(
        '{"bundles": {"k1": {"accessToken": "a", "refreshToken": "rt"}}, "drop": []}')
    assert McpViewStore(tmp_path).bundles() == {"k1": {"accessToken": "a"}}
