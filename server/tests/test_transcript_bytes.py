"""#3728: background sweeps re-read whole transcripts over sshfs many times a minute.

``transcript_bytes`` caches each transcript and re-reads only the appended tail;
these tests pin both the bandwidth property (bytes actually read) and correctness
under every non-append change (rewrite, truncation, replacement, deletion)."""
from __future__ import annotations

import asyncio
import builtins
import json
import os

import pytest

from server.sessions import replay, transcript_bytes as tb


@pytest.fixture(autouse=True)
def _fresh_cache(monkeypatch):
    tb.clear()
    monkeypatch.setattr(tb, "_budget_bytes", 64 * 1024 * 1024)
    yield
    tb.clear()


def _line(i: int, role: str = "user") -> str:
    msg = ({"content": f"q{i}"} if role == "user"
           else {"model": "claude", "content": [{"type": "text", "text": f"a{i}"}]})
    return json.dumps({"type": role, "uuid": f"{role[0]}{i}", "message": msg}) + "\n"


def _turns(lo: int, hi: int) -> str:
    return "".join(_line(i) + _line(i, "assistant") for i in range(lo, hi))


class _ReadCounter:
    """Counts bytes returned by ``read()`` on files opened in binary mode."""

    def __init__(self, monkeypatch):
        self.bytes = 0
        real_open = builtins.open
        counter = self

        class _Wrapped:
            def __init__(self, f):
                self._f = f

            def read(self, *a):
                data = self._f.read(*a)
                counter.bytes += len(data)
                return data

            def __getattr__(self, name):
                return getattr(self._f, name)

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return self._f.__exit__(*exc)

        def fake_open(path, mode="r", *a, **k):
            f = real_open(path, mode, *a, **k)
            return _Wrapped(f) if "b" in mode else f
        monkeypatch.setattr(tb, "open", fake_open, raising=False)


def test_unchanged_file_is_not_reread(tmp_path, monkeypatch):
    p = tmp_path / "t.jsonl"
    p.write_text(_turns(0, 50))
    reads = _ReadCounter(monkeypatch)
    first = tb.read_transcript_bytes(str(p))
    assert reads.bytes == p.stat().st_size
    assert tb.read_transcript_bytes(str(p)) is first
    assert reads.bytes == p.stat().st_size + tb._VERIFY_BYTES  # 2nd: overlap only


def test_append_reads_only_the_tail(tmp_path, monkeypatch):
    p = tmp_path / "t.jsonl"
    p.write_text(_turns(0, 200))
    tb.read_transcript_bytes(str(p))
    reads = _ReadCounter(monkeypatch)
    tail = _turns(200, 201)
    with open(p, "a") as f:
        f.write(tail)
    data = tb.read_transcript_bytes(str(p))
    assert data == p.read_bytes()
    assert reads.bytes == tb._VERIFY_BYTES + len(tail.encode())


def test_rewrite_in_place_with_growth_is_detected(tmp_path):
    p = tmp_path / "t.jsonl"
    p.write_text(_turns(0, 5))
    tb.read_transcript_bytes(str(p))
    st = p.stat()
    with open(p, "r+") as f:        # same inode, different prefix, larger
        f.write(_turns(10, 16))
    assert p.stat().st_ino == st.st_ino
    assert tb.read_transcript_bytes(str(p)) == p.read_bytes()


def test_truncation_and_replacement_are_reread(tmp_path):
    p = tmp_path / "t.jsonl"
    p.write_text(_turns(0, 5))
    tb.read_transcript_bytes(str(p))
    p.write_text(_turns(0, 2))                          # shrink
    assert tb.read_transcript_bytes(str(p)) == p.read_bytes()
    other = tmp_path / "new.jsonl"
    other.write_text(_turns(0, 9))
    os.replace(other, p)                                # new inode
    assert tb.read_transcript_bytes(str(p)) == p.read_bytes()


def test_same_size_rewrite_is_reread_even_with_the_same_mtime(tmp_path):
    p = tmp_path / "t.jsonl"
    p.write_text(_line(1))
    tb.read_transcript_bytes(str(p))
    st = p.stat()
    p.write_text(_line(2))                              # same length, new bytes
    os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns))    # mtime granularity hides it
    assert tb.read_transcript_bytes(str(p)) == p.read_bytes()


def test_missing_file_is_none_and_drops_the_entry(tmp_path):
    p = tmp_path / "t.jsonl"
    p.write_text(_turns(0, 3))
    tb.read_transcript_bytes(str(p))
    p.unlink()
    assert tb.read_transcript_bytes(str(p)) is None
    assert tb.cached_bytes() == 0


def test_budget_evicts_lru_and_skips_oversized(tmp_path, monkeypatch):
    a, b, big = (tmp_path / n for n in ("a.jsonl", "b.jsonl", "big.jsonl"))
    a.write_text("x" * 600 + "\n")
    b.write_text("y" * 600 + "\n")
    big.write_text("z" * 2000 + "\n")
    monkeypatch.setattr(tb, "_budget_bytes", 1000)
    tb.read_transcript_bytes(str(a))
    tb.read_transcript_bytes(str(b))                    # evicts a
    assert tb.cached_bytes() == 601
    assert tb.read_transcript_bytes(str(big)) == big.read_bytes()   # served, not cached
    assert tb.cached_bytes() == 601


def test_zero_budget_disables_cache(tmp_path, monkeypatch):
    monkeypatch.setattr(tb, "_budget_bytes", 0)
    p = tmp_path / "t.jsonl"
    p.write_text(_turns(0, 2))
    assert tb.read_transcript_bytes(str(p)) == p.read_bytes()
    assert tb.cached_bytes() == 0


def test_iter_jsonl_skips_garbage_partial_and_non_dict_lines(tmp_path):
    p = tmp_path / "t.jsonl"
    p.write_bytes(b'{"a":1}\n\n  \nnot json\n[1,2]\n{"b":"\xff\xfe2"}\r\n{"c":')
    assert list(tb.iter_jsonl(str(p))) == [{"a": 1}, {"b": "2"}]


def test_partial_trailing_line_completes_on_next_read(tmp_path):
    p = tmp_path / "t.jsonl"
    full = _line(1)
    p.write_text(full[:10])                             # writer mid-append
    assert list(tb.iter_jsonl(str(p))) == []
    with open(p, "a") as f:
        f.write(full[10:])
    assert [o["uuid"] for o in tb.iter_jsonl(str(p))] == ["u1"]


def test_repeated_replay_of_a_growing_transcript_matches_a_cold_parse(tmp_path):
    p = tmp_path / "t.jsonl"
    p.write_text(_turns(0, 30))
    for hi in range(31, 36):
        warm = asyncio.run(replay.replay_window(str(p), limit=2))
        tb.clear()
        cold = asyncio.run(replay.replay_window(str(p), limit=2))
        assert warm == cold
        with open(p, "a") as f:
            f.write(_turns(hi - 1, hi))
