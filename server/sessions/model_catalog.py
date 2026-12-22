"""Model list for the session model selector — a 1-to-1 mirror of the `claude`
binary's `/model` picker.

The stable contract is the binary's own catalog: the ``models[]`` array it returns
from the SDK ``initialize`` control request (``{value, resolvedModel, displayName,
description, supportedEffortLevels, …}``). Its aliases auto-resolve to the latest
model, so a new release (Opus 5.5, Fable 5.2, Sonnet 5.5, Haiku 5.5 on CLI 2.1.339)
reaches the picker with no code change here.

**How the list is built (in order of preference):**

1. *Initialize probe* — ``_query_binary()`` runs the binary once in stream-json
   mode, sends ``initialize`` on stdin and reads the ``control_response``. It runs
   in a throwaway scratch ``HOME`` with a minimal environment — no inherited
   config-dir variable (the CLI falls back to ``$HOME/.claude``), no account dir,
   no API key, no OAuth token (constitution II) — so
   the list is host- and account-independent — the plain alias rows, without the
   per-account "overflow" pinned ids a signed-in picker adds. It makes no model
   call and takes well under a second. The result is cached for the process and
   persisted under ``~/.cache/viberpit/`` keyed by the binary's ``(realpath, size,
   mtime_ns)``; ``refresh()`` clears both (e.g. after a binary upgrade).

   This replaced a byte scan of the binary for the picker's JS array literal
   (#3150/#3300/#3510): from CLI 2.1.339 the bundle ships as bytecode, the literal
   is gone, and the scan silently fell through to the static list on every start.

2. *Static fallback* (``ALIASES``) — used when the binary cannot be found or the
   probe fails. It is also the validation set (``is_known_alias``): every alias
   the binary still accepts, including ones the current picker no longer lists
   (``best``, ``opusplan``, the ``[1m]`` variants).

Pinned ids (e.g. "claude-haiku-4-5") remain accepted as free-text input; they are
simply not part of the alias list. Account authorization (Max/plan gating, 1M-context
beta, etc.) is enforced by the binary/account, not here.
"""
from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import tempfile
from pathlib import Path

from .claude_bin import resolve_claude_bin

log = logging.getLogger("ccswitch.model_catalog")

# Static fallback + validation set: every alias the `claude` /model picker accepted
# as of v2.1.197, in picker order. catalog() prefers the live binary's list over this.
ALIASES: list[str] = [
    "default",
    "sonnet",
    "opus",
    "haiku",
    "fable",
    "best",
    "sonnet[1m]",
    "opus[1m]",
    "fable[1m]",
    "opusplan",
]

_LABELS: dict[str, str] = {
    "default": "Default",
    "sonnet": "Sonnet",
    "opus": "Opus",
    "haiku": "Haiku",
    "fable": "Fable",
    "best": "Best",
    "sonnet[1m]": "Sonnet (1M context)",
    "opus[1m]": "Opus (1M context)",
    "fable[1m]": "Fable (1M context)",
    "opusplan": "Opus Plan",
}

# Module-level cache of catalog rows, populated on first catalog() call; cleared by refresh().
_cache: list[dict] | None = None

_REQUEST_ID = "viberpit-model-catalog"
_INIT_REQUEST = json.dumps({"type": "control_request", "request_id": _REQUEST_ID,
                            "request": {"subtype": "initialize"}}) + "\n"
# Measured at ~0.1 s warm, ~1.3 s cold (CLI 2.1.339); generous for a loaded host.
_PROBE_TIMEOUT_S = 20.0
# The only inherited variables: enough to exec the binary, nothing that names an account.
_PASSTHROUGH_ENV = ("PATH", "LANG", "LC_ALL", "TMPDIR")


def _label_for(alias: str) -> str:
    """Return the display label for *alias*, deriving it for aliases not in _LABELS.

    Known aliases use the curated label. Unknown future aliases (e.g. a new
    "nova" tier) get a title-cased name with "(1M context)" appended for the
    ``[1m]`` variant, so new aliases surface usefully without a code change.
    """
    if alias in _LABELS:
        return _LABELS[alias]
    base = re.sub(r"\[1m\]$", "", alias, flags=re.IGNORECASE)
    label = base.title()
    if base != alias:
        label += " (1M context)"
    return label


def _row(model: dict) -> dict | None:
    """One ``initialize.models[]`` entry as a picker row, or None without an id."""
    value = model.get("value")
    if not isinstance(value, str) or not value:
        return None
    label = model.get("displayName")
    row = {"id": value, "label": label if isinstance(label, str) and label else _label_for(value)}
    description = model.get("description")
    if isinstance(description, str) and description:
        row["description"] = description
    return row


def _parse_initialize(stdout: str) -> list[dict] | None:
    """The picker rows from the binary's stream-json stdout, or None when it holds
    no successful ``initialize`` response with at least one model."""
    for line in stdout.splitlines():
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        if not isinstance(msg, dict) or msg.get("type") != "control_response":
            continue
        resp = msg.get("response")
        if not isinstance(resp, dict) or resp.get("request_id") != _REQUEST_ID:
            continue
        if resp.get("subtype") != "success":
            return None
        models = (resp.get("response") or {}).get("models")
        if not isinstance(models, list):
            return None
        rows = [r for r in (_row(m) for m in models if isinstance(m, dict)) if r]
        return rows or None
    return None


def _query_binary(binary_path: str) -> list[dict] | None:
    """Ask the binary for its model catalog via ``initialize``; None on any failure.

    Runs with a scratch HOME that is deleted afterwards and only ``_PASSTHROUGH_ENV``
    inherited, so the CLI's config dir defaults to ``<scratch>/.claude`` and no account
    state is read or written. Deliberately NOT ``account_auth.helper_env``: that builds
    an account's env, and this probe must have none.
    Synchronous: callers on the event loop go through ``asyncio.to_thread``
    (``api/models.py``), and the wait is a blocking ``communicate`` that holds no GIL.
    """
    with tempfile.TemporaryDirectory(prefix="viberpit-model-probe-") as scratch:
        env = {k: os.environ[k] for k in _PASSTHROUGH_ENV if k in os.environ}
        env.update(HOME=scratch, CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC="1")
        try:
            proc = subprocess.run(
                [binary_path, "-p", "--input-format", "stream-json",
                 "--output-format", "stream-json", "--verbose"],
                input=_INIT_REQUEST, capture_output=True, text=True, errors="replace",
                env=env, cwd=scratch, timeout=_PROBE_TIMEOUT_S, check=False)
        except (OSError, subprocess.SubprocessError) as exc:
            log.debug("model_catalog: initialize probe failed: %s", exc)
            return None
    rows = _parse_initialize(proc.stdout)
    if rows is None:
        log.debug("model_catalog: no initialize models (exit %s): %s",
                  proc.returncode, proc.stderr[-500:])
    return rows


def _persist_path() -> Path:
    """Where the last probe result lives across restarts (#3510)."""
    return Path.home() / ".cache" / "viberpit" / "model-catalog.json"


def _binary_key(binary_path: str) -> list | None:
    """``[realpath, st_size, st_mtime_ns]`` of the binary — the persisted cache key."""
    try:
        real = os.path.realpath(binary_path)
        st = os.stat(real)
    except OSError:
        return None
    return [real, st.st_size, st.st_mtime_ns]


def _load_persisted(key: list) -> list[dict] | None:
    """The rows persisted for exactly this binary ``key``, or None.

    Most edge restarts are ViberPit deploys against the same ``claude`` binary,
    so the probe only has to run after a CLI upgrade (#3510).
    """
    try:
        data = json.loads(_persist_path().read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("key") != key:
        return None
    rows = data.get("rows")
    if not isinstance(rows, list) or not rows or not all(
            isinstance(r, dict) and isinstance(r.get("id"), str)
            and isinstance(r.get("label"), str) for r in rows):
        return None
    return rows


def _store_persisted(key: list, rows: list[dict]) -> None:
    """Persist ``rows`` for ``key`` (atomic replace; failures only cost a reprobe)."""
    path = _persist_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps({"key": key, "rows": rows}))
        os.replace(tmp, path)
    except OSError as exc:
        log.debug("model_catalog: could not persist probe result: %s", exc)


def _probe(binary_path: str) -> list[dict] | None:
    """The binary's catalog rows: the persisted result if the binary is unchanged,
    else a fresh probe (persisted on success)."""
    key = _binary_key(binary_path)
    if key is not None:
        cached = _load_persisted(key)
        if cached is not None:
            return cached
    discovered = _query_binary(binary_path)
    if discovered is not None and key is not None:
        _store_persisted(key, discovered)
    return discovered


def _static_rows() -> list[dict]:
    return [{"id": a, "label": _label_for(a)} for a in ALIASES]


def _live_rows() -> list[dict]:
    """The catalog rows from the running binary, falling back to ``ALIASES``."""
    global _cache
    if _cache is None:
        # Probe the SAME binary the SDK session factory runs (resolve_claude_bin,
        # the single source of truth) so the picker and the runtime can't diverge.
        path = resolve_claude_bin()
        discovered = _probe(path) if path else None
        if discovered is not None:
            log.debug("model_catalog: probed %d models from %s", len(discovered), path)
            _cache = discovered
        else:
            log.info("model_catalog: initialize probe returned nothing; using static fallback")
            _cache = _static_rows()
    return _cache


def refresh() -> None:
    """Clear the cached catalog so the next ``catalog()`` call re-probes the binary.

    Call this after a binary upgrade or via ``GET /api/models?refresh=1``. Also
    drops the persisted probe result, so the re-probe really reruns the binary.
    """
    global _cache
    _cache = None
    try:
        _persist_path().unlink(missing_ok=True)
    except OSError as exc:
        log.debug("model_catalog: could not drop persisted probe result: %s", exc)


def catalog() -> list[dict]:
    """The picker list as ``[{"id", "label", "description"?}]``, in picker order."""
    return [dict(r) for r in _live_rows()]


def is_known_alias(name: str) -> bool:
    """True if *name* is in the static alias list.

    Uses the static ``ALIASES`` (not the live binary list) for deterministic
    validation — a value that passed validation must remain valid across restarts
    regardless of which binary version is running.
    """
    return name in ALIASES


# Canonical model tiers, CHEAPEST FIRST. The single ordered source of truth: the
# model-approval policy matches against it, the self-directed switch rule compares
# ranks with it, and automations/model_pick.AUTO_MODEL_POOL derives from it.
# Server mirror of web/src/session/modelName.ts TIERS (constitution VI: one tier
# definition, not four).
TIER_ORDER: list[str] = ["haiku", "sonnet", "opus", "fable"]

_TIER_ALIASES: frozenset[str] = frozenset(TIER_ORDER)


def normalized_alias(model: str | None) -> str | None:
    """*model* lowercased with its context tag stripped (``fable[1m]`` → ``fable``),
    or None when no model is given.

    The single normalization used by both ``model_tier`` and the approval policy's
    denylist matching, so an untiered alias like ``best`` is matched the same way a
    tiered one is.
    """
    if not model:
        return None
    return model.strip().lower().split("[", 1)[0]


def model_tier(model: str | None) -> str | None:
    """The tier of a model alias or pinned id, or None when it has no fixed tier
    (None / "" / "default" / "best" / unknown ids).

    A None tier does NOT mean "ungated" — the approval policy also matches the bare
    alias, so `best` and `default` can be put on the denylist by name."""
    base = normalized_alias(model)
    if base is None:
        return None
    m = re.match(r"^claude-(opus|sonnet|haiku|fable)-", base)
    if m:
        return m.group(1)
    if base in _TIER_ALIASES:
        return base
    if base == "opusplan":
        return "opus"
    return None


def tier_rank(model: str | None) -> int | None:
    """Cost rank of *model* within TIER_ORDER (0 = cheapest), or None when the
    model has no fixed tier (None / "" / "default" / "best" / unknown ids).

    A None rank means no honest cheaper/costlier comparison exists — callers must
    treat it as indeterminate rather than defaulting a direction.
    """
    tier = model_tier(model)
    return TIER_ORDER.index(tier) if tier is not None else None
