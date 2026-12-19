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
    from server.mcp_health import probe as MP
    from viberpit import accounts
    import server.mcp_health.probe as mp
    monkeypatch.setattr(accounts, "_anthropic_account_names", lambda: ["anth", "off"])
    monkeypatch.setattr(mp, "is_account_helper_ready", lambda n: n == "anth")
    ready, _ = await MP.select_accounts(None)
    assert ready == ["anth"]
