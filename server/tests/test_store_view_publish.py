"""Edge side of the runner-local account store: the non-secret store view the primary pushes
over ``creds_sync``, built from the primary's own files and scanned before it leaves."""
import json

from tests.helpers import temp_env


def test_build_store_view_reads_the_primary_files_for_manifest_accounts_only():
    with temp_env():
        from viberpit import paths, account_registry, ledger
        from server.sessions import store_view_publish as pub
        account_registry.register_account("a", "anthropic")
        (paths.ensure_root() / "store").mkdir(exist_ok=True)
        paths.store_claude_json_path("a").write_text(json.dumps({"userID": "u"}))
        paths.store_claude_json_path("orphan").write_text("{}")
        paths.shared_claude_json_path().write_text(json.dumps({"mcpServers": {"x": {}}}))
        with ledger.locked_ledger() as led:
            ledger.set_status(led, "a", "ok")
        view = pub.build_store_view()
        assert set(view) == set(pub.VIEW_KEYS)
        assert set(view["claude_json"]) == {"a"} and view["ledger"]["a"]["status"] == "ok"
        assert view["claude_shared"]["mcpServers"] == {"x": {}}


def test_build_store_view_of_an_empty_store_is_all_empty_mappings():
    with temp_env():
        from viberpit import paths
        from server.sessions import store_view_publish as pub
        paths.config_path().parent.mkdir(parents=True, exist_ok=True)
        paths.config_path().write_text(json.dumps({"rotation": "x"}))
        view = pub.build_store_view()
        assert view["config"] == {"rotation": "x"}  # the raw file, not the dataclass
        assert {k: v for k, v in view.items() if k not in ("manifest", "config")} == {
            "ledger": {}, "claude_json": {}, "claude_shared": {}, "mcp_clients": {}}
        assert view["manifest"]["accounts"] == {}


def test_scan_flags_secret_shaped_values_but_not_token_like_keys():
    from server.sessions import store_view_publish as pub
    clean = {"manifest": {"accounts": {}}, "config": {}, "ledger": {}, "mcp_clients": {},
             "claude_json": {"a": {"claudeCodeFirstTokenDate": "2026", "cached": {"maxTokens": 4}}},
             "claude_shared": {}}
    assert pub.scan_view_for_secrets(clean) == []
    dirty = dict(clean, claude_json={"a": {"mcpServers": {"s": {"headers": {"Authorization": "Bearer abc"}}}}})
    assert pub.scan_view_for_secrets(dirty) == ["claude_json.a.mcpServers.s.headers.Authorization"]
    leaked = dict(clean, ledger={"a": {"refreshToken": "x"}})
    assert pub.scan_view_for_secrets(leaked)  # key-marker scan still covers the store files


def test_scan_walks_lists_and_flags_api_keys_and_jwts():
    from server.sessions import store_view_publish as pub
    view = {"manifest": {}, "config": {}, "ledger": {}, "mcp_clients": {},
            "claude_json": {"a": {"keys": ["fine", "sk-ant-oat01-xyz"]}},
            "claude_shared": {"jwt": "eyJhbGciOiJIUzI1NiJ9.e30.sig"}}
    assert pub.scan_view_for_secrets(view) == ["claude_json.a.keys[1]", "claude_shared.jwt"]
    assert pub.SECRET_VALUE_RE.search("not Bearer at start") is None
    assert pub.SECRET_VALUE_RE.search("bearer abc") is not None          # any case
    assert pub.SECRET_VALUE_RE.search("BEARER abc") is not None
    assert pub.SECRET_VALUE_RE.search(
        "https://x/cb?token=eyJhbGciOiJIUzI1NiJ9.e30.sig") is not None  # JWT anywhere
    keyed = dict(view, claude_json={}, claude_shared={}, ledger={"a": {"refreshToken": "x"}})
    assert pub.scan_view_for_secrets(keyed) == ["ledger.a.refreshToken"]


def test_mcp_client_secrets_are_redacted_so_the_view_still_ships():
    with temp_env():
        from viberpit import paths
        from server.sessions import store_view_publish as pub
        paths.store_dir().mkdir(parents=True, exist_ok=True)
        paths.shared_mcp_clients_path().write_text(json.dumps({"https://issuer/": {
            "client_id": "c", "client_secret": "s3cret", "registration_access_token": "rat",
            "other_secret": "x", "id_token": "y", "redirect_uris": ["http://localhost/cb"]}}))
        view = pub.build_store_view()
        assert view["mcp_clients"] == {"https://issuer/": {
            "client_id": "c", "redirect_uris": ["http://localhost/cb"]}}
        assert pub.scan_view_for_secrets(view) == []
        assert "s3cret" not in json.dumps(view)
