"""Cached directory of connected browsers across the owner's Anthropic accounts."""
from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime

from server.browsers.probe import Browser, ProbeResult, probe_account
from server.db.clock import naive_utc_now
from server.mcp_health.probe import select_accounts

CACHE_TTL_S = 60.0
REFRESH_DEBOUNCE_S = 10.0


@dataclass(frozen=True)
class DirectorySnapshot:
    probed_at: datetime | None
    results: dict[str, ProbeResult] = field(default_factory=dict)

    def browsers(self) -> list[Browser]:
        return sorted((b for r in self.results.values() for b in r.browsers),
                      key=lambda b: (b.account, b.connected_at_ms))

    def find(self, device_id: str) -> Browser | None:
        return next((b for b in self.browsers() if b.device_id == device_id), None)


class BrowserDirectory:
    def __init__(self, *, clock: Callable[[], float] = time.monotonic,
                 probe: Callable[[str], Awaitable[ProbeResult]] = probe_account) -> None:
        self._clock = clock
        self._probe = probe
        self._snap = DirectorySnapshot(None)
        self._at: float | None = None
        self._lock = asyncio.Lock()

    def _fresh(self, refresh: bool) -> bool:
        if self._at is None:
            return False
        age = self._clock() - self._at
        return age < (REFRESH_DEBOUNCE_S if refresh else CACHE_TTL_S)

    async def snapshot(self, *, refresh: bool = False) -> DirectorySnapshot:
        if self._fresh(refresh):
            return self._snap
        async with self._lock:
            if self._fresh(refresh):                      # a concurrent caller just probed
                return self._snap
            accounts, _ = await select_accounts(None)
            results = await asyncio.gather(*(self._probe(a) for a in accounts))
            self._snap = DirectorySnapshot(naive_utc_now(), {r.account: r for r in results})
            self._at = self._clock()
            return self._snap


_directory: BrowserDirectory | None = None


def get_directory() -> BrowserDirectory:
    global _directory
    if _directory is None:
        _directory = BrowserDirectory()
    return _directory
