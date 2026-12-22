"""Tests for server.sessions.model_catalog.

The live catalog comes from the `claude` binary's own ``initialize`` handshake
(``models[]``). The probe tests run a real subprocess: a tiny shell script that
plays the binary's part, so the spawn, the scrubbed environment, the stdin
request and the stream-json parse are all exercised end to end.
"""
from __future__ import annotations

import json
import os
import stat
import textwrap

import pytest

from server.sessions import model_catalog as mc

# The rows the real binary (CLI 2.1.339) returns from an isolated, credential-less
# config dir — the shape the probe must parse.
_ROWS = [
    {"value": "default", "resolvedModel": "claude-opus-5-5",
     "displayName": "Default (recommended)",
     "description": "Use the default model (currently Opus 5.5) · $4/$20 per Mtok"},
    {"value": "opus", "resolvedModel": "claude-opus-5-5", "displayName": "Opus",
     "description": "Opus 5.5 · Best for everyday, complex tasks · $4/$20 per Mtok"},
    {"value": "fable", "resolvedModel": "claude-fable-5-2", "displayName": "Fable",
     "description": "Fable 5.2 · Most capable for your hardest and longest-running tasks"},
    {"value": "sonnet", "resolvedModel": "claude-sonnet-5-5", "displayName": "Sonnet",
     "description": "Sonnet 5.5 · Efficient for routine tasks · $2/$10 per Mtok"},
    {"value": "haiku", "resolvedModel": "claude-haiku-5-5", "displayName": "Haiku",
     "description": "Haiku 5.5 · Fastest for quick answers"},
]
_EXPECTED = [{"id": r["value"], "label": r["displayName"], "description": r["description"]}
             for r in _ROWS]


def _response(models, *, subtype="success", request_id=None) -> str:
    return json.dumps({
        "type": "control_response",
        "response": {"subtype": subtype, "request_id": request_id or mc._REQUEST_ID,
                     "response": {"models": models}},
    })


def _fake_binary(tmp_path, stdout_lines, *, sleep_s: float = 0, name="claude"):
    """A shell script standing in for `claude`: records its argv, env and stdin,
    counts its runs, then prints ``stdout_lines``."""
    out = tmp_path / f"{name}.stdout"
    out.write_text("\n".join(stdout_lines) + "\n")
    script = tmp_path / name
    script.write_text(textwrap.dedent(f"""\
        #!/bin/sh
        echo run >> "{tmp_path}/{name}.runs"
        env > "{tmp_path}/{name}.env"
        echo "$@" > "{tmp_path}/{name}.argv"
        cat > "{tmp_path}/{name}.stdin"
        sleep {sleep_s}
        cat "{out}"
        """))
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    return script


def _runs(tmp_path, name="claude") -> int:
    p = tmp_path / f"{name}.runs"
    return len(p.read_text().splitlines()) if p.exists() else 0


@pytest.fixture(autouse=True)
def _isolated(monkeypatch, tmp_path):
    """Isolate each test from the module cache and the persisted probe result."""
    monkeypatch.setattr(mc, "_persist_path", lambda: tmp_path / "cache" / "model-catalog.json")
    monkeypatch.setattr(mc, "_cache", None)


# --------------------------------------------------------------------------- #
# Static fallback (ALIASES) and validation                                     #
# --------------------------------------------------------------------------- #

def test_static_aliases_include_core_tiers():
    # ALIASES is the floor: every alias the binary still accepts.
    for alias in ("default", "sonnet", "opus", "haiku", "fable", "best", "opusplan"):
        assert alias in mc.ALIASES


def test_is_known_alias():
    assert mc.is_known_alias("opus") is True
    assert mc.is_known_alias("fable") is True
    assert mc.is_known_alias("opus[1m]") is True
    assert mc.is_known_alias("best") is True
    assert mc.is_known_alias("claude-haiku-4-5") is False  # pinned ids are free-text, not aliases


def test_label_for_known_aliases():
    assert mc._label_for("opus") == "Opus"
    assert mc._label_for("sonnet[1m]") == "Sonnet (1M context)"
    assert mc._label_for("default") == "Default"


def test_label_for_unknown_alias_derives_title_case():
    assert mc._label_for("nova") == "Nova"
    assert mc._label_for("nova[1m]") == "Nova (1M context)"


# --------------------------------------------------------------------------- #
# The initialize probe                                                         #
# --------------------------------------------------------------------------- #

def test_probe_parses_the_initialize_models(tmp_path):
    binary = _fake_binary(tmp_path, ['{"type":"system","subtype":"noise"}', _response(_ROWS)])
    assert mc._query_binary(str(binary)) == _EXPECTED


def test_probe_sends_initialize_over_stream_json(tmp_path):
    binary = _fake_binary(tmp_path, [_response(_ROWS)])
    mc._query_binary(str(binary))
    argv = (tmp_path / "claude.argv").read_text().split()
    assert "-p" in argv
    assert argv[argv.index("--input-format") + 1] == "stream-json"
    assert argv[argv.index("--output-format") + 1] == "stream-json"
    request = json.loads((tmp_path / "claude.stdin").read_text())
    assert request["type"] == "control_request"
    assert request["request"]["subtype"] == "initialize"
    assert request["request_id"] == mc._REQUEST_ID


def test_probe_runs_in_a_scratch_config_with_no_credentials(monkeypatch, tmp_path):
    """Host-independent and credential-free (constitution II): the probe must never
    see an account dir, an API key or an OAuth token."""
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-secret")
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "oauth-secret")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", "/home/someone/.claude-accounts/a")
    binary = _fake_binary(tmp_path, [_response(_ROWS)])
    mc._query_binary(str(binary))
    env = dict(line.split("=", 1) for line in
               (tmp_path / "claude.env").read_text().splitlines() if "=" in line)
    assert "ANTHROPIC_API_KEY" not in env
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in env
    assert "CLAUDE_CONFIG_DIR" not in env  # the CLI falls back to the scratch $HOME/.claude
    assert env["HOME"] != os.environ["HOME"]
    assert not os.path.exists(env["HOME"]), "scratch dir must be removed"


def test_probe_falls_back_to_the_alias_label(tmp_path):
    binary = _fake_binary(tmp_path, [_response([{"value": "nova[1m]"}, {"displayName": "no id"}])])
    assert mc._query_binary(str(binary)) == [{"id": "nova[1m]", "label": "Nova (1M context)"}]


@pytest.mark.parametrize("stdout", [
    [],
    ["not json at all"],
    [_response(_ROWS, subtype="error")],
    [_response(_ROWS, request_id="someone-else")],
    [_response([])],
    [_response("nope")],
])
def test_probe_degrades_to_none(tmp_path, stdout):
    assert mc._query_binary(str(_fake_binary(tmp_path, stdout))) is None


def test_probe_of_a_missing_binary_is_none(tmp_path):
    assert mc._query_binary(str(tmp_path / "nope")) is None


def test_probe_times_out_to_none(monkeypatch, tmp_path):
    monkeypatch.setattr(mc, "_PROBE_TIMEOUT_S", 0.3)
    binary = _fake_binary(tmp_path, [_response(_ROWS)], sleep_s=5)
    assert mc._query_binary(str(binary)) is None


# --------------------------------------------------------------------------- #
# catalog() — live probe, persistence, fallback                                #
# --------------------------------------------------------------------------- #

def test_catalog_uses_the_live_binary_via_the_shared_resolver(monkeypatch, tmp_path):
    """The picker must probe the SAME binary the SDK session factory runs, so the
    two can never diverge (constitution VI)."""
    binary = _fake_binary(tmp_path, [_response(_ROWS)])
    monkeypatch.setattr(mc, "resolve_claude_bin", lambda: str(binary))
    assert mc.catalog() == _EXPECTED


def test_catalog_falls_back_to_static_when_binary_not_found(monkeypatch):
    monkeypatch.setattr(mc, "resolve_claude_bin", lambda: None)
    cat = mc.catalog()
    assert [e["id"] for e in cat] == mc.ALIASES
    assert all(set(e) == {"id", "label"} for e in cat)


def test_catalog_falls_back_to_static_when_the_probe_fails(monkeypatch, tmp_path):
    binary = _fake_binary(tmp_path, ["garbage"])
    monkeypatch.setattr(mc, "resolve_claude_bin", lambda: str(binary))
    assert [e["id"] for e in mc.catalog()] == mc.ALIASES


def test_unchanged_binary_is_probed_once_across_restarts(monkeypatch, tmp_path):
    binary = _fake_binary(tmp_path, [_response(_ROWS)])
    monkeypatch.setattr(mc, "resolve_claude_bin", lambda: str(binary))
    assert mc.catalog() == _EXPECTED
    mc._cache = None  # a process restart: the module cache is gone, the file is not
    assert mc.catalog() == _EXPECTED
    assert _runs(tmp_path) == 1


def test_changed_binary_is_reprobed(monkeypatch, tmp_path):
    binary = _fake_binary(tmp_path, [_response(_ROWS)])
    monkeypatch.setattr(mc, "resolve_claude_bin", lambda: str(binary))
    mc.catalog()
    mc._cache = None
    st = binary.stat()
    os.utime(binary, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))  # a CLI upgrade
    mc.catalog()
    assert _runs(tmp_path) == 2


def test_failed_probe_is_not_persisted(monkeypatch, tmp_path):
    binary = _fake_binary(tmp_path, ["garbage"])
    monkeypatch.setattr(mc, "resolve_claude_bin", lambda: str(binary))
    mc.catalog()
    assert not mc._persist_path().exists()


@pytest.mark.parametrize("content", [
    "not json",
    "[]",
    # The pre-#initialize format (an alias list from the retired byte scan) must
    # not be served as rows — it reprobes instead.
    "AS_OLD_FORMAT",
])
def test_unusable_persisted_file_reprobes(monkeypatch, tmp_path, content):
    binary = _fake_binary(tmp_path, [_response(_ROWS)])
    monkeypatch.setattr(mc, "resolve_claude_bin", lambda: str(binary))
    if content == "AS_OLD_FORMAT":
        content = json.dumps({"key": mc._binary_key(str(binary)), "aliases": ["opus"]})
    mc._persist_path().parent.mkdir(parents=True)
    mc._persist_path().write_text(content)
    assert mc.catalog() == _EXPECTED
    assert _runs(tmp_path) == 1


def test_refresh_clears_the_cache_and_the_persisted_result(monkeypatch, tmp_path):
    binary = _fake_binary(tmp_path, [_response(_ROWS)])
    monkeypatch.setattr(mc, "resolve_claude_bin", lambda: str(binary))
    mc.catalog()
    mc.refresh()
    assert mc._cache is None
    assert not mc._persist_path().exists()
    mc.catalog()
    assert _runs(tmp_path) == 2


# --------------------------------------------------------------------------- #
# model_tier() — tier extraction helper                                       #
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("model,expected", [
    (None, None),
    ("", None),
    ("fable", "fable"),
    ("Fable", "fable"),
    ("fable[1m]", "fable"),
    ("claude-fable-5", "fable"),
    ("claude-fable-5-2", "fable"),
    ("opus", "opus"),
    ("opus[1m]", "opus"),
    ("opusplan", "opus"),
    ("claude-opus-4-8", "opus"),
    ("claude-opus-5-5", "opus"),
    ("sonnet", "sonnet"),
    ("claude-sonnet-5-5", "sonnet"),
    ("haiku", "haiku"),
    ("claude-haiku-5-5", "haiku"),
    ("default", None),
    ("best", None),
    ("something-unknown", None),
])
def test_model_tier(model, expected):
    assert mc.model_tier(model) == expected
