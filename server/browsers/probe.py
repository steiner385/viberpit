"""Probe one account for connected Chrome browsers (Claude in Chrome cloud bridge).

Spawns the session binary's ``--claude-in-chrome-mcp`` stdio server under the account's scratch
mirror (``helper_env``, never the real cfg dir) and speaks newline-delimited JSON-RPC:
initialize -> notifications/initialized -> tools/list -> tools/call list_connected_browsers.
Protocol facts: docs/superpowers/spikes/2026-12-19-claude-in-chrome-verification.md."""
from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from server.mcp_health.probe import ProbeSkipped, _cfg_dir_for, _global_sem
from server.sessions.account_auth import account_store_io, helper_env
from server.sessions.claude_bin import resolve_claude_bin

log = logging.getLogger(__name__)

_PROTOCOL_VERSION = "2025-06-18"
_TOOL = "list_connected_browsers"
_NOT_CONNECTED = "Browser extension is not connected"


@dataclass(frozen=True)
class Browser:
    device_id: str
    name: str
    os_platform: str
    connected_at_ms: int
    account: str

    def to_json(self) -> dict:
        return {"deviceId": self.device_id, "name": self.name, "osPlatform": self.os_platform,
                "connectedAt": self.connected_at_ms, "account": self.account}


@dataclass(frozen=True)
class ProbeResult:
    account: str
    browsers: tuple[Browser, ...]
    error: str | None


class _Unsupported(Exception):
    """The binary or its bridge does not offer what the probe needs."""


def _as_array(text: str) -> list | None:
    try:
        data = json.loads(text)
    except ValueError:
        return None
    return data if isinstance(data, list) else None


def _browsers(account: str, rows: list) -> tuple[Browser, ...]:
    out: list[Browser] = []
    for r in rows:
        if not isinstance(r, dict) or not r.get("deviceId"):
            continue
        at = r.get("connectedAt")
        out.append(Browser(device_id=str(r["deviceId"]), name=str(r.get("name") or ""),
                           os_platform=str(r.get("osPlatform") or ""),
                           connected_at_ms=at if isinstance(at, int) else 0, account=account))
    return tuple(out)


def parse_list_result(account: str, text: str) -> tuple[Browser, ...] | None:
    """Browsers from one ``list_connected_browsers`` text block; ``None`` = not connected.
    Raises ValueError for text that is neither (so a vendor change is not read as "no browser")."""
    rows = _as_array(text)
    if rows is not None:
        return _browsers(account, rows)
    if text.lstrip().startswith(_NOT_CONNECTED):
        return None
    raise ValueError("unrecognised list_connected_browsers answer")


def _parse_blocks(account: str, texts: list[str]) -> tuple[Browser, ...] | None:
    """The first block that is a JSON array wins; later blocks (vendor instructions) are ignored."""
    for t in texts:
        if _as_array(t) is not None:
            return parse_list_result(account, t)
    if texts:
        return parse_list_result(account, texts[0])
    raise ValueError("empty list_connected_browsers answer")


async def _default_spawn(*argv: str, env: dict[str, str]) -> Any:
    return await asyncio.create_subprocess_exec(
        *argv, env=env, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL)


class _Rpc:
    def __init__(self, proc: Any) -> None:
        self._proc = proc
        self._id = 0

    async def _send(self, msg: dict) -> None:
        self._proc.stdin.write((json.dumps(msg) + "\n").encode())
        await self._proc.stdin.drain()

    async def notify(self, method: str) -> None:
        await self._send({"jsonrpc": "2.0", "method": method})

    async def call(self, method: str, params: dict) -> dict:
        self._id += 1
        await self._send({"jsonrpc": "2.0", "id": self._id, "method": method, "params": params})
        while True:
            line = await self._proc.stdout.readline()
            if not line:
                raise _Unsupported("claude-in-chrome server exited")
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            if isinstance(msg, dict) and msg.get("id") == self._id:
                if "error" in msg:
                    raise _Unsupported(f"{method} failed")
                result = msg.get("result")
                return result if isinstance(result, dict) else {}


async def _exchange(proc: Any) -> list[str]:
    rpc = _Rpc(proc)
    await rpc.call("initialize", {"protocolVersion": _PROTOCOL_VERSION, "capabilities": {},
                                  "clientInfo": {"name": "viberpit", "version": "1"}})
    await rpc.notify("notifications/initialized")
    tools = (await rpc.call("tools/list", {})).get("tools") or []
    if _TOOL not in {t.get("name") for t in tools if isinstance(t, dict)}:
        raise _Unsupported(f"{_TOOL} not offered")
    res = await rpc.call("tools/call", {"name": _TOOL, "arguments": {}})
    if res.get("isError"):
        raise _Unsupported(f"{_TOOL} returned an error")
    return [c["text"] for c in res.get("content") or []
            if isinstance(c, dict) and c.get("type") == "text" and isinstance(c.get("text"), str)]


async def _kill(proc: Any) -> None:
    try:
        if getattr(proc, "returncode", None) is None:
            proc.kill()
        await proc.wait()
    except ProcessLookupError:
        pass


async def _attempt(account: str, argv: list[str], env: dict[str, str], spawn: Callable[..., Awaitable[Any]],
                   timeout_s: float) -> tuple[Browser, ...] | None:
    proc = await spawn(*argv, env=env)
    try:
        async with asyncio.timeout(timeout_s):
            return _parse_blocks(account, await _exchange(proc))
    finally:
        await _kill(proc)


async def _probe(account: str, spawn: Callable[..., Awaitable[Any]], timeout_s: float,
                 retry_delay_s: float) -> ProbeResult:
    binary = await asyncio.to_thread(resolve_claude_bin)
    if not binary:
        return ProbeResult(account, (), "unsupported: claude binary not found")
    cfg = await account_store_io(_cfg_dir_for, account)
    if cfg is None:
        return ProbeResult(account, (), "no config dir on this host")
    env = await account_store_io(helper_env, str(cfg), account)
    if env.get("CLAUDE_CONFIG_DIR") == str(cfg):          # scratch fail-open: never use the real dir
        return ProbeResult(account, (), "no scratch config mirror")
    argv = [binary, "--claude-in-chrome-mcp"]
    for attempt in (0, 1):
        async with _global_sem():                          # the retry sleep holds no slot
            found = await _attempt(account, argv, env, spawn, timeout_s)
        if found is not None:
            return ProbeResult(account, found, None)
        if attempt == 0:
            await asyncio.sleep(retry_delay_s)
    return ProbeResult(account, (), None)                  # still not connected: an empty answer


async def probe_account(account: str, *, spawn: Callable[..., Awaitable[Any]] | None = None,
                        timeout_s: float = 30.0, retry_delay_s: float = 2.0) -> ProbeResult:
    """Browsers connected under *account*. Never raises for per-account failures: they come back
    as ``ProbeResult.error``."""
    try:
        return await _probe(account, spawn or _default_spawn, timeout_s, retry_delay_s)
    except _Unsupported as exc:
        return ProbeResult(account, (), f"unsupported: {exc}")
    except TimeoutError:
        return ProbeResult(account, (), "timeout")
    except ProbeSkipped as exc:
        return ProbeResult(account, (), str(exc.args[0]) if exc.args else "skipped")
    except ValueError as exc:
        return ProbeResult(account, (), f"unsupported: {exc}")
    except OSError as exc:
        return ProbeResult(account, (), f"unsupported: cannot start claude ({type(exc).__name__})")
    except Exception as exc:
        log.warning("browser probe failed account=%s", account, exc_info=True)
        return ProbeResult(account, (), f"error: {type(exc).__name__}")
