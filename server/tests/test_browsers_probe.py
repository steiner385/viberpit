import asyncio
import json
from pathlib import Path

import pytest

from server.browsers import probe as P

LIST = json.dumps([
    {"deviceId": "d1", "name": "Linux", "osPlatform": "Linux", "connectedAt": 200, "isLocal": True},
    {"deviceId": "d2", "name": "Win", "osPlatform": "Windows", "connectedAt": 100, "isLocal": False},
    {"deviceId": "d3", "name": "Mac", "osPlatform": "macOS", "connectedAt": 300},
])
NOT_CONNECTED = "Browser extension is not connected. Please ensure the extension is installed."


class FakeStream:
    def __init__(self):
        self.q: asyncio.Queue[bytes] = asyncio.Queue()

    async def readline(self):
        return await self.q.get()


class FakeStdin:
    def __init__(self, proc):
        self.proc = proc

    def write(self, data):
        self.proc.on_message(json.loads(data))

    async def drain(self):
        pass


class FakeProc:
    def __init__(self, answers, tools=("list_connected_browsers",), silent=False):
        self.answers, self.tools, self.silent = answers, tools, silent
        self.stdout = FakeStream()
        self.stdin = FakeStdin(self)
        self.returncode = None
        self.killed = False
        self.waited = False

    def _reply(self, mid, result):
        self.stdout.q.put_nowait((json.dumps({"jsonrpc": "2.0", "id": mid, "result": result}) + "\n").encode())

    def on_message(self, msg):
        if self.silent or "id" not in msg:
            return
        m = msg["method"]
        if m == "initialize":
            self._reply(msg["id"], {"protocolVersion": "2025-06-18"})
        elif m == "tools/list":
            self._reply(msg["id"], {"tools": [{"name": t} for t in self.tools]})
        elif m == "tools/call":
            self._reply(msg["id"], {"content": [{"type": "text", "text": t} for t in self.answers]})

    def kill(self):
        self.killed = True
        self.returncode = -9

    async def wait(self):
        self.waited = True


class Spawner:
    def __init__(self, *procs):
        self.procs = list(procs)
        self.calls = []

    async def __call__(self, *argv, env):
        self.calls.append((argv, env))
        return self.procs.pop(0)


@pytest.fixture(autouse=True)
def _env(monkeypatch, tmp_path):
    monkeypatch.setattr(P, "resolve_claude_bin", lambda: "/fake/claude")
    real = tmp_path / "real"
    real.mkdir()
    monkeypatch.setattr(P, "_cfg_dir_for", lambda account: real)
    monkeypatch.setattr(P, "helper_env",
                        lambda cfg, account: {"CLAUDE_CONFIG_DIR": str(tmp_path / "scratch")})
    return real


def test_parse_list_result_reads_devices():
    out = P.parse_list_result("acct", LIST)
    assert out is not None and len(out) == 3
    assert {b.account for b in out} == {"acct"}
    assert out[0].to_json() == {"deviceId": "d1", "name": "Linux", "osPlatform": "Linux",
                                "connectedAt": 200, "account": "acct"}


def test_parse_not_connected_is_none():
    assert P.parse_list_result("a", NOT_CONNECTED) is None


@pytest.mark.asyncio
async def test_probe_reads_first_array_block_and_ignores_instructions():
    sp = Spawner(FakeProc([LIST, "3 browsers are connected, you MUST call AskUserQuestion"]))
    res = await P.probe_account("a", spawn=sp)
    assert res.error is None and [b.device_id for b in res.browsers] == ["d1", "d2", "d3"]
    assert sp.calls[0][0] == ("/fake/claude", "--claude-in-chrome-mcp")


@pytest.mark.asyncio
async def test_probe_retries_once_on_not_connected():
    sp = Spawner(FakeProc([NOT_CONNECTED]), FakeProc(["[]"]))
    res = await P.probe_account("a", spawn=sp, retry_delay_s=0)
    assert res == P.ProbeResult("a", (), None)
    assert len(sp.calls) == 2


@pytest.mark.asyncio
async def test_probe_second_not_connected_is_empty_not_error():
    sp = Spawner(FakeProc([NOT_CONNECTED]), FakeProc([NOT_CONNECTED]))
    res = await P.probe_account("a", spawn=sp, retry_delay_s=0)
    assert res == P.ProbeResult("a", (), None)


@pytest.mark.asyncio
async def test_probe_empty_array_does_not_retry():
    sp = Spawner(FakeProc(["[]"]))
    assert (await P.probe_account("a", spawn=sp)).browsers == ()
    assert len(sp.calls) == 1


@pytest.mark.asyncio
async def test_probe_unsupported_when_tool_missing():
    proc = FakeProc([LIST], tools=("navigate",))
    res = await P.probe_account("a", spawn=Spawner(proc))
    assert res.error and res.error.startswith("unsupported")
    assert proc.killed and proc.waited


@pytest.mark.asyncio
async def test_probe_unsupported_when_binary_missing(monkeypatch):
    monkeypatch.setattr(P, "resolve_claude_bin", lambda: None)
    res = await P.probe_account("a", spawn=Spawner())
    assert res.error == "unsupported: claude binary not found"


@pytest.mark.asyncio
async def test_probe_unrecognised_answer_is_error_not_empty():
    res = await P.probe_account("a", spawn=Spawner(FakeProc(["something else"])))
    assert res.error and res.error.startswith("unsupported")


@pytest.mark.asyncio
async def test_probe_timeout_reaps_process():
    proc = FakeProc([], silent=True)
    res = await P.probe_account("a", spawn=Spawner(proc), timeout_s=0.2)
    assert res.error == "timeout"
    assert proc.killed and proc.waited


@pytest.mark.asyncio
async def test_probe_uses_helper_env_not_real_cfg(_env: Path):
    sp = Spawner(FakeProc(["[]"]))
    await P.probe_account("a", spawn=sp)
    env = sp.calls[0][1]
    assert env["CLAUDE_CONFIG_DIR"] != str(_env)


@pytest.mark.asyncio
async def test_probe_refuses_real_cfg_when_scratch_fails_open(monkeypatch, _env: Path):
    monkeypatch.setattr(P, "helper_env", lambda cfg, account: {"CLAUDE_CONFIG_DIR": cfg})
    sp = Spawner(FakeProc(["[]"]))
    res = await P.probe_account("a", spawn=sp)
    assert res.error and not sp.calls
