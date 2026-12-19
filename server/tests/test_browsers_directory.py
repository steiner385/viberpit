import pytest
from server.browsers import directory as D
from server.browsers.probe import Browser, ProbeResult


class Clock:
    t = 1000.0

    def __call__(self):
        return self.t


def _mk(monkeypatch, names=("a", "b")):
    calls = []

    async def fake_select(account):
        return list(names), []

    async def fake_probe(account):
        calls.append(account)
        return ProbeResult(account, (Browser(f"{account}-dev", "n", "Linux", 5, account),), None)

    monkeypatch.setattr(D, "select_accounts", fake_select)
    clock = Clock()
    return D.BrowserDirectory(clock=clock, probe=fake_probe), clock, calls


@pytest.mark.asyncio
async def test_directory_caches_for_60s(monkeypatch):
    d, clock, calls = _mk(monkeypatch)
    s1 = await d.snapshot()
    clock.t += 59
    assert await d.snapshot() is s1 and len(calls) == 2
    clock.t += 2
    await d.snapshot()
    assert len(calls) == 4


@pytest.mark.asyncio
async def test_directory_refresh_debounced_10s(monkeypatch):
    d, clock, calls = _mk(monkeypatch)
    await d.snapshot()
    clock.t += 5
    await d.snapshot(refresh=True)
    assert len(calls) == 2
    clock.t += 6
    await d.snapshot(refresh=True)
    assert len(calls) == 4


@pytest.mark.asyncio
async def test_directory_probes_only_selected_accounts(monkeypatch):
    d, _, calls = _mk(monkeypatch, names=("anthropic1",))
    snap = await d.snapshot()
    assert calls == ["anthropic1"] and set(snap.results) == {"anthropic1"}


@pytest.mark.asyncio
async def test_snapshot_browsers_sorted_and_find(monkeypatch):
    d, _, _ = _mk(monkeypatch, names=("b", "a"))
    snap = await d.snapshot()
    assert [b.account for b in snap.browsers()] == ["a", "b"]
    assert snap.find("b-dev").account == "b" and snap.find("zzz") is None
    assert snap.probed_at is not None


@pytest.mark.asyncio
async def test_select_accounts_excludes_non_anthropic_and_unready(monkeypatch):
    from viberpit import accounts
    import server.mcp_health.probe as MP
    monkeypatch.setattr(accounts, "_anthropic_account_names", lambda: ["anth", "off"])
    monkeypatch.setattr(MP, "is_account_helper_ready", lambda n: n == "anth")
    ready, _ = await MP.select_accounts(None)
    assert ready == ["anth"]


@pytest.mark.asyncio
async def test_one_accounts_unexpected_error_does_not_fail_snapshot(monkeypatch, tmp_path):
    from server.browsers import probe as P

    async def fake_select(account):
        return ["good", "bad"], []

    def boom(cfg, account):
        if account == "bad":
            raise RuntimeError("store down")
        return {"CLAUDE_CONFIG_DIR": str(tmp_path / "scratch")}

    class Proc:
        returncode = None

        def __init__(self):
            self.stdout = type("S", (), {"q": [], "readline": None})()
            self.out = []
            self.stdin = self

        def write(self, data):
            import json
            m = json.loads(data)
            if "id" not in m:
                return
            r = {"initialize": {}, "tools/list": {"tools": [{"name": "list_connected_browsers"}]},
                 "tools/call": {"content": [{"type": "text", "text": json.dumps(
                     [{"deviceId": "g1", "name": "n", "osPlatform": "Linux", "connectedAt": 1}])}]}}[m["method"]]
            self.out.append((json.dumps({"id": m["id"], "result": r}) + "\n").encode())

        async def drain(self):
            pass

        def kill(self):
            self.returncode = -9

        async def wait(self):
            pass

    async def spawn(*argv, env):
        p = Proc()

        async def readline():
            return p.out.pop(0)

        p.stdout.readline = readline
        return p

    async def probe(account):
        return await P.probe_account(account, spawn=spawn, retry_delay_s=0)

    monkeypatch.setattr(D, "select_accounts", fake_select)
    monkeypatch.setattr(P, "resolve_claude_bin", lambda: "/fake/claude")
    monkeypatch.setattr(P, "_cfg_dir_for", lambda a: tmp_path)
    monkeypatch.setattr(P, "helper_env", boom)
    snap = await D.BrowserDirectory(probe=probe).snapshot()
    assert snap.results["bad"].error == "error: RuntimeError"
    assert snap.results["good"].error is None
    assert [b.device_id for b in snap.browsers()] == ["g1"]
