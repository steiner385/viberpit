"""Integration glue: token validity, usage caching, selection, sync-back, registry."""
import fcntl
import logging
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from . import account_registry, brand, copilot, credential_envelope, fleet_role, ledger, oauth, paths
from .account_names import aliases_store_root
from .config import Config, load_config
from .creds import capture_cfg_mcp, merge_keep_later, read_credentials, read_json, split_credentials, write_credentials, write_json_secure
from .engines import AgentEngine
from .quota import REASON_SETUP_TOKEN_SCOPE, UNSUPPORTED, QuotaSnapshot, unknown_snapshot
from .selector import AllAccountsBusy, Picked, eligible_names, select_picked

log = logging.getLogger(__name__)


@dataclass
class AuthFailure:
    account: str
    status: int | None
    body: str | None
    path: str
    token_expires_at: int | None
    attempts: int


_auth_failure_sink: Callable[[AuthFailure], None] | None = None

# Process-local set of accounts whose refresh token returned HTTP 400 (dead grant).
# Once an account lands here, usage_for() exits immediately without touching the
# network — 400 means the token family is truly dead, not just expired.  Cleared
# only by mark_reauthenticated() so the fast-skip is sticky until the user re-auths.
_dead_accounts: set[str] = set()

# Process-local FAST PATH for accounts whose setup-token scope gap has already been
# logged at WARNING this process. The gap is permanent until a re-auth, but its
# UNSUPPORTED snapshot only caches for the usage TTL, so every lapse re-detects it —
# repeats log at INFO rather than re-filing an auto-error per TTL (#1575). This set
# is NOT the sole source of truth for the log-level decision: it resets on every
# daemon restart, so _setup_token_usage_fallback also checks the ledger's persisted
# snapshot (ledger.last_recorded_usage), which survives a restart (#2505). Cleared
# when the token proves scoped or by mark_reauthenticated().
_scope_gap_warned: set[str] = set()


def set_auth_failure_sink(fn: "Callable[[AuthFailure], None] | None") -> None:
    """Register (or clear) the sink that receives an AuthFailure at each needs-reauth flip.

    The core stays DB-free: the server registers a queue-backed sink at startup. When
    unset (CLI usage) emission is a no-op beyond the existing log line.
    """
    global _auth_failure_sink
    _auth_failure_sink = fn


def emit_auth_failure(f: AuthFailure) -> None:
    sink = _auth_failure_sink
    if sink is None:
        return
    try:
        sink(f)
    except Exception:  # never let instrumentation break the auth path
        log.warning("emit_auth_failure: sink raised", exc_info=True)


# Per-account refresh locks. Anthropic refresh tokens are single-use (rotate on
# refresh), so two concurrent refreshers (e.g. the web server's usage poller AND
# an API request) would race: one consumes the token, the other's refresh fails.
# Serialize refresh+persist per account, and re-check after acquiring so the loser
# uses the freshly-persisted token instead of refreshing again.
_refresh_locks: dict[str, threading.Lock] = {}
_refresh_locks_guard = threading.Lock()


def _account_lock(name: str) -> threading.Lock:
    with _refresh_locks_guard:
        return _refresh_locks.setdefault(name, threading.Lock())


@contextmanager
def _refresh_guard(name: str):
    """Serialise an account's refresh+persist across threads AND processes.

    ``_account_lock`` only spans one process, but token refresh happens in three
    that can run concurrently against the same account — the web daemon (usage
    poller), the edge (in-process mode), and the standalone `ccswitch` CLI.
    Because refresh tokens are single-use, a cross-process race makes one process
    consume the token while another, holding the now-stale copy, gets
    ``invalid_grant`` and falsely flips the account to needs-reauth.

    The per-process ``threading.Lock`` serialises threads (``flock`` ownership is
    per-process, so it cannot); the ``flock`` on ``store/<name>.refresh.lock``
    serialises across processes. Advisory and auto-released on fd close / process
    death — no stale-lock cleanup needed. Callers re-read the slot inside the
    guard so the race loser uses the freshly-persisted rotated token.
    """
    with _account_lock(name):
        paths.ensure_root()
        store = paths.store_dir()
        store.mkdir(parents=True, exist_ok=True)
        os.chmod(store, 0o700)
        lock_path = store / f"{name}.refresh.lock"
        fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)


class RefreshDeferred(Exception):
    """This process may not refresh *account*'s token; the primary daemon will.

    Raised by :func:`ensure_valid_token` on a fleet WORKER instead of calling the
    Anthropic token endpoint. Deliberately NOT an :class:`oauth.AuthError`: the
    grant is not known to be dead, the slot is merely stale until the primary's
    idle-token sweep (one ``poll_interval``, 60 s by default) rotates it, so no
    caller may flip the account to needs-reauth on it. A caller that needs a
    token NOW falls back exactly as it does for a dead grant — the stored
    setup-token (``oauth_env_for``) or a short back-off — and retries.
    """

    def __init__(self, account: str) -> None:
        super().__init__(
            f"{account}: token refresh is deferred to the primary daemon — this "
            "host is a runner (worker role or runner-view sentinel)")
        self.account = account


def is_refresh_authority() -> bool:
    """True iff THIS process may call the Anthropic token endpoint for a Claude account.

    Refresh tokens are single-use, and the ``flock`` in :func:`_refresh_guard` is
    taken by the kernel of the host that opens the file: on a runner whose store
    is an sshfs mount of the primary's it never reaches the primary (verified
    against the live mount in both directions, #2625), so a refresh on each host
    is unserialised against the other and the loser's ``invalid_grant`` falsely
    flips the account to needs-reauth. Until the credential broker lands, exactly
    one host — the primary — refreshes. A worker holds no slot: it launches from
    the primary's envelope only and never refreshes, fetches usage or syncs back.
    """
    return not fleet_role.is_worker()


def runner_uses_envelope(name: str) -> bool:
    """True iff this process is a runner that launches *name* from a broker envelope (#2629).

    Such a runner holds no refresh token and no slot. Until the primary's first ``creds_sync``
    delivers an envelope for the account this is False, and the worker has no credential to
    launch with (the launch is refused upstream); it never falls back to a slot.
    """
    return fleet_role.is_worker() and credential_envelope.runner_store().holds(name)


def _anthropic_account_names() -> list[str]:
    if fleet_role.is_worker():
        # A worker's store/ holds no slots: the manifest snapshot alone defines the account
        # set (spec §2). load_manifest, not all_entries — that would rediscover a stray slot.
        return sorted(
            n for n, e in account_registry.load_manifest().accounts.items()
            if e.provider == account_registry.PROVIDER_ANTHROPIC
        )
    d = paths.store_dir()
    if not d.exists():
        return []
    # `Path.glob` — unlike a shell glob — does NOT hide dotfiles, so `*.cred.json`
    # matches a bare `.cred.json` whose stem is "". Such a slot is not an account:
    # it is shared state that a caller with an empty account name wrote over the
    # store root. Enumerating it hands the rotation picker a nameless account.
    return sorted(
        stem for stem in (p.name[: -len(".cred.json")] for p in d.glob("*.cred.json"))
        if not aliases_store_root(stem)
    )


def anthropic_slot_paths() -> list[Path]:
    """The credential slots in the store that belong to a REAL account.

    The one place the store is enumerated as FILES, mirroring
    _anthropic_account_names() (the one place it is enumerated as NAMES) so a stray
    dotfile cannot be picked up by one and skipped by the other.
    """
    return [paths.slot_path(n) for n in _anthropic_account_names()]


def provider_of(name: str) -> str:
    """The account's provider, READ FROM THE MANIFEST — never inferred.

    This used to answer ``"anthropic"`` for any name it did not recognise, so a
    typo, a stale session row, or an account type this build predates all resolved
    silently to the Claude OAuth launch path. It now raises
    :class:`~viberpit.account_registry.UnknownAccountError`; callers that must
    degrade (the usage sweep) catch it and report "unknown", which is safe,
    instead of acting on a wrong provider.
    """
    if aliases_store_root(name):
        # A nameless/dotted name collapses every per-account path onto the shared
        # store root; it is never a real account.
        raise account_registry.UnknownAccountError(name)
    return account_registry.provider_of(name)


def provider_or_none(name: str) -> str | None:
    """``provider_of`` for callers that ask "is this account provider X?".

    Returns None — never a default provider — when the account is not in the
    manifest. Every caller compares the result against a specific provider
    (``== copilot.PROVIDER``), so an unregistered account answers "no" to every
    such question and no provider-specific machinery (a Copilot proxy, a Codex
    app-server) is started on its behalf. That is the safe answer; the old
    ``provider_of`` returning ``"anthropic"`` for an unknown name was not, because
    it made the Claude launch path the silent default for a name nobody had
    declared.

    It also degrades on a manifest FAULT, not just an unknown name. The manifest
    lives on the account store, which is the sshfs mount that produced torn reads
    on 2026-09-04 (#1005), and this function sits on hot paths — ``configdir.compose``
    (every spawn and reassign), the orchestrator's rotation and the driver — where
    ``Path.exists()`` used to swallow the same faults. A transient ``EIO``/
    ``ESTALE``/``PermissionError`` therefore answers "no provider-specific
    machinery" (the safe answer, as above) instead of aborting a spawn.
    ``provider_of`` stays strict for callers that want the error.
    """
    try:
        return provider_of(name)
    except account_registry.UnknownAccountError:
        return None
    except (account_registry.AccountRegistryError, OSError) as e:
        account_registry.warn_once(
            f"provider_or_none:{type(e).__name__}",
            "provider_or_none(%s): the account manifest is unreadable (%s) — "
            "degrading to 'no provider'", name, e)
        return None


def all_accounts() -> list[tuple[str, str]]:
    """``(name, provider)`` for every registered account, from the MANIFEST.

    Filesystem discovery (``_anthropic_account_names`` /
    ``copilot.copilot_account_names``) is reachable only through
    ``account_registry.discover_filesystem_accounts``, i.e. the importer and the
    ``ccswitch accounts import`` repair command.
    """
    return [(e.name, e.provider) for e in account_registry.all_entries()]


def _account_names() -> list[str]:
    return sorted({n for n, _ in all_accounts()})


def _is_fresh(blob: dict, cfg: Config) -> bool:
    return blob.get("expiresAt", 0) - int(time.time() * 1000) > cfg.expiry_skew_sec * 1000


def _slot_expires_at(name: str) -> int | None:
    try:
        return read_credentials(paths.slot_path(name)).get("expiresAt")
    except Exception:
        return None


# The claude.ai scope Remote Control's session bridge checks on the server. A
# setup-token never carries it; only the browser login's slot does (spike
# docs/superpowers/specs/spikes/2026-11-24-remote-control-auth-spike.md).
REMOTE_CONTROL_SCOPE = "user:sessions:claude_code"

SLOT_OK = "ok"
SLOT_LOGIN_NEEDED = "login_needed"
SLOT_MISSING = "missing"

# Ledger key: the authority's last refresh of this slot was REJECTED (400/401).
# Persisted, not process-local, because the daemon refreshes while the edge
# renders the accounts list.
_SLOT_REFRESH_REJECTED = "slotRefreshRejected"


def _note_slot_refresh(name: str, *, rejected: bool) -> None:
    """Record (or clear) a rejected slot refresh. Best-effort bookkeeping: a ledger
    fault must never change the outcome of the refresh it describes."""
    try:
        with ledger.locked_ledger() as led:
            if rejected:
                led["accounts"].setdefault(name, {})[_SLOT_REFRESH_REJECTED] = True
            elif name in led["accounts"]:
                led["accounts"][name].pop(_SLOT_REFRESH_REJECTED, None)
    except Exception:  # noqa: BLE001 — never let bookkeeping break the auth path
        log.warning("slot refresh outcome not recorded for %s", name, exc_info=True)


def clear_slot_refresh_rejection(name: str) -> None:
    """A fresh browser login was just captured into *name*'s slot: drop any recorded
    refresh rejection. Called by ``auth_login.install_claude_login`` only."""
    _note_slot_refresh(name, rejected=False)


def _slot_status_from(name: str, ledger_acct: dict) -> str:
    """``slot_status`` against an already-read ledger row (``list_accounts`` holds the
    ledger lock, so it cannot take it again)."""
    try:
        blob = read_json(paths.slot_path(name))
    except (OSError, ValueError):
        return SLOT_MISSING
    if not isinstance(blob, dict) or not blob.get("accessToken"):
        return SLOT_MISSING
    if not blob.get("refreshToken"):
        return SLOT_LOGIN_NEEDED
    if REMOTE_CONTROL_SCOPE not in (blob.get("scopes") or []):
        return SLOT_LOGIN_NEEDED
    rt_expires = blob.get("refreshTokenExpiresAt")
    if isinstance(rt_expires, (int, float)) and rt_expires <= time.time() * 1000:
        return SLOT_LOGIN_NEEDED
    if ledger_acct.get(_SLOT_REFRESH_REJECTED):
        return SLOT_LOGIN_NEEDED
    return SLOT_OK


def slot_status(name: str) -> str:
    """Can *name*'s browser-login slot back Remote Control? ``ok`` | ``login_needed`` | ``missing``.

    Metadata only — presence of the tokens, ``scopes``, ``refreshTokenExpiresAt`` and a
    recorded refresh rejection — so it never decrypts, logs or returns a token. An
    expired ACCESS token is still ``ok``: the refresh authority renews it on demand.
    Independent of inference health: ``_setup_token_usage_fallback`` keeps an account
    with a dead slot ``ok`` for launches, and this is where that dead slot shows.
    """
    led = ledger.read_ledger()
    return _slot_status_from(name, led["accounts"].get(name, {}))


def ensure_valid_token(name: str) -> dict:
    """Return a non-expired claudeAiOauth blob, refreshing + persisting if needed.

    Refresh is serialized per account (single-use refresh tokens); the caller that
    loses the race re-reads the freshly-persisted token instead of double-refreshing.
    """
    cfg = load_config()
    blob = read_credentials(paths.slot_path(name))
    if _is_fresh(blob, cfg):
        return blob
    with _refresh_guard(name):
        # Re-read inside the guard: another thread OR process may have just
        # refreshed + persisted while we waited on the cross-process lock.
        blob = read_credentials(paths.slot_path(name))
        if _is_fresh(blob, cfg):
            return blob
        # A blob with no usable refreshToken (e.g. an empty `{}` slot left by a
        # reauth that failed mid-write) cannot be refreshed — it is a dead token
        # family. Surface it as AuthError, the canonical needs-reauth signal, so
        # callers route it through the existing recovery/needs-reauth path instead
        # of letting a bare KeyError escape and crash the whole usage sweep.
        if not blob.get("refreshToken"):
            raise oauth.AuthError("credential slot has no refreshToken")
        if not is_refresh_authority():
            raise RefreshDeferred(name)
        rejection: oauth.AuthError | None = None
        try:
            new_blob = oauth.refresh_access_token(
                blob["refreshToken"], blob,
                max_retries=cfg.retry_max_retries, max_total_sec=cfg.retry_max_total_sec)
        except oauth.AuthError as e:
            rejection = e
        else:
            write_credentials(paths.slot_path(name), new_blob)
    # Recorded after the guard is released: the ledger has its own flock, and
    # nesting it inside the refresh flock would order the two locks for the first time.
    _note_slot_refresh(name, rejected=rejection is not None)
    if rejection is not None:
        raise rejection
    return new_blob


def acquire_valid_token(name: str) -> dict:
    """Like ensure_valid_token, but recover a lost rotation before giving up.

    If our slot's refresh token is rejected (AuthError), the live `cfg/` dir may
    hold a token the SDK rotated that the poller never captured. sync_back pulls it
    into the slot; if that yields a fresh token we use it instead of flipping the
    account to needs-reauth. Idle accounts with no fresher copy re-raise, so the
    genuine-dead-token case still surfaces.

    A WORKER's refresh is deferred to the primary (RefreshDeferred): it has no slot and its
    sync_back is a no-op, so there is nothing to recover and the deferral is re-raised.
    """
    try:
        return ensure_valid_token(name)
    except RefreshDeferred:
        raise
    except oauth.AuthError:
        sync_back(name)
        cfg = load_config()
        blob = read_credentials(paths.slot_path(name))
        if _is_fresh(blob, cfg):
            # The recovered rotation is a live grant: drop any rejection the
            # failed attempt just recorded against the slot.
            _note_slot_refresh(name, rejected=False)
            return blob
        raise


# Sentinel: no setup-token exists, so the caller should perform its normal
# needs-reauth flip. Distinct from `None`, which the fallback returns to mean
# "setup-token present, account kept ok, but usage is unknown".
_NO_SETUP_TOKEN: object = object()


def _record_health(name: str, state: str, detail: str | None = None) -> None:
    """Mirror a needs-reauth / recovered transition into the account manifest.

    Best-effort and deliberately RARE: only credential-state transitions are
    recorded, never the routine "usage fetched OK" outcome. The manifest is a
    fleet-replicated file whose revision counter is meant to mean "identity
    changed", so stamping it on every poll would churn it once per account per
    minute. The ledger stays the live health signal; this is the durable,
    human-readable record of it.

    Swallows registry faults: on a runner (``ManifestNotWritable``) or for an
    account that is not registered, the auth path must proceed unchanged — this
    is bookkeeping, not a gate.
    """
    try:
        account_registry.set_health(name, state, detail=detail)
    except account_registry.AccountRegistryError:
        log.debug("account health not recorded for %s (not the manifest writer, "
                  "or account not registered)", name)
    except Exception:  # noqa: BLE001 — never let bookkeeping break the auth path
        log.warning("account health write failed for %s", name, exc_info=True)


def _note_usage_fetch_failure(name: str) -> None:
    """Record a failed usage fetch in the ledger (grows the shared cooldown)."""
    with ledger.locked_ledger() as led:
        ledger.note_usage_fetch_failure(led, name, time.time())


def _setup_token_usage_fallback(name: str, now: datetime, retry_kw: dict) -> "QuotaSnapshot | object":
    """Auth fallback for accounts that hold a long-lived setup-token.

    A setup-token (``sk-ant-oat01``) makes the account launch-capable via
    ``CLAUDE_CODE_OAUTH_TOKEN`` even when the slot's browser-OAuth token is dead,
    so the usage path must NOT flip such an account to needs-reauth. Returns
    ``_NO_SETUP_TOKEN`` when no token exists, so the caller proceeds to its normal
    needs-reauth flip. NEVER logs the token.

    A FAILED read here is one of two very different things, and the usage
    endpoint's own answer cannot tell them apart — it refuses a setup-token
    minted with the narrow ``user:inference`` scope with a 429, the same status
    a genuine throttle sends. So the failure is confirmed against the profile
    endpoint (``oauth.has_usage_scope``), which refuses a scope-less token
    explicitly:

    * scope absent → a permanent capability gap, not a transient fault: no amount
      of retrying earns the token the ``user:profile`` scope it lacks (see
      ``setup_token_oauth``). Record ``UNSUPPORTED`` with
      ``REASON_SETUP_TOKEN_SCOPE`` so the UI can say "re-authenticate" rather
      than leaving quota blank. ``record_usage`` caches it under the normal TTL,
      so the doomed call stops repeating yet re-checks once the TTL lapses — a
      re-minted, broader-scoped token recovers on its own.
    * scope present, or the oracle could not answer → we genuinely do not know:
      back off through the ledger-shared (bounded) cooldown exactly like every
      other transient usage failure, and return None. Recording UNSUPPORTED
      here would tell the user to re-authenticate an account whose credential
      is fine.

    ``selector.usage_known`` already treats ``UNSUPPORTED`` exactly as it
    treated ``None``, so rotation is unchanged either way.
    """
    from . import crypto
    tok = crypto.read_oauth_token(name)
    if not tok:
        return _NO_SETUP_TOKEN
    try:
        u = oauth.fetch_usage(tok, **retry_kw)
    except (oauth.AuthError, oauth.UsageError, oauth.TransientError) as e:
        if not _setup_token_lacks_usage_scope(name, tok):
            _scope_gap_warned.discard(name)
            # INFO, not WARNING: a scoped setup-token backing off from a 429/5xx is
            # routine and self-healing (the ledger cooldown already handles it) —
            # WARNING is the auto-error filing floor, so this re-filed every throttle
            # as an issue (#1773).
            log.info("usage_for(%s): setup-token usage fetch failed (%s) but the token "
                     "carries the usage scope — transient, backing off", name, e)
            with ledger.locked_ledger() as led:
                ledger.note_usage_fetch_failure(led, name, time.time())
                ledger.set_status(led, name, "ok")
            return None
        with ledger.locked_ledger() as led:
            prev = ledger.last_recorded_usage(led, name)
        already_recorded = (prev is not None and prev.availability == UNSUPPORTED
                            and prev.reason == REASON_SETUP_TOKEN_SCOPE)
        log.log(logging.INFO if (name in _scope_gap_warned or already_recorded)
                else logging.WARNING,
                "usage_for(%s): setup-token lacks the user:profile scope (usage endpoint "
                "said: %s); keeping ok, quota UNSUPPORTED until the account is "
                "re-authenticated", name, e)
        _scope_gap_warned.add(name)
        u = unknown_snapshot("anthropic", fetched_at=now, availability=UNSUPPORTED,
                             reason=REASON_SETUP_TOKEN_SCOPE)
    else:
        _scope_gap_warned.discard(name)
    with ledger.locked_ledger() as led:
        ledger.record_usage(led, name, u, now)
        ledger.set_status(led, name, "ok")
    # Returned, not swallowed to None: the very next call reads this same snapshot
    # back out of the cache, so returning None here would make the first call and
    # the second disagree about the same state.
    return u


def _setup_token_lacks_usage_scope(name: str, tok: str) -> bool:
    """True only on the server's EXPLICIT scope refusal. NEVER logs the token.

    Any other outcome — scope present, token dead, oracle unreachable — is False:
    "could not confirm the gap" must fall through to the transient path, never
    to a permanent UNSUPPORTED verdict.
    """
    try:
        return not oauth.has_usage_scope(tok)
    except (oauth.AuthError, oauth.TransientError, oauth.UsageError) as e:
        log.debug("usage_for(%s): scope probe could not answer (%s)", name, e)
        return False


def usage_for(name: str, *, allow_refresh: bool = True, path: str = "unknown") -> QuotaSnapshot | None:
    """Cached-or-fetched usage. Returns None and marks needs-reauth if auth fails.

    Args:
        name: Account name.
        allow_refresh: When True (default), expired tokens are refreshed via
            oauth.refresh_access_token exactly as before.  When False (live-session
            mode), sync_back is called first to pick up any SDK-rotated token; if
            the token is still expired after sync_back, returns None WITHOUT
            refreshing and WITHOUT marking needs-reauth (the live SDK owns the
            token family and will refresh on its next request).

    On a fleet WORKER nothing is fetched at all (spec §6): the last sample the
    primary's poller recorded is returned whatever its age (an unknown snapshot if none).
    """
    try:
        provider = provider_of(name)
    except account_registry.UnknownAccountError:
        # The account is not registered. Report "usage unknown" rather than
        # guessing a provider — the old anthropic fallback would refresh, and
        # possibly flip to needs-reauth, against a credential slot that belongs to
        # nobody.
        log.warning("usage_for(%s): not in the account manifest — usage unknown", name)
        return None
    if provider in (copilot.PROVIDER, account_registry.PROVIDER_OPENAI):
        # Process-backed quota: the Copilot proxy's /usage and the Codex
        # app-server's account/rateLimits/read are readable only through a process
        # the server owns. server/usage/process_quota.py starts one on demand,
        # reads, and persists into the canonical ledger path; this synchronous
        # core (CLI, selector probes, the poller) only ever reads what it left,
        # judged fresh on the process TTL (ledger.usage_cache_ttl_for). It must
        # never look for an Anthropic credential slot these accounts do not have,
        # and an empty ledger is "not read yet", never a fetch failure — arming
        # the shared cooldown here would block the refresher's next attempt.
        cfg = load_config()
        now = datetime.now(timezone.utc)
        with ledger.locked_ledger() as led:
            cached = ledger.cached_usage(led, name, cfg, now)
        if cached is not None or provider == copilot.PROVIDER:
            # Copilot keeps None for "nothing fresh": the rotation monitor reads
            # consecutive None polls as an unreachable account, and a proxy that
            # cannot be started for a whole process TTL is exactly that.
            return cached
        return unknown_snapshot(account_registry.PROVIDER_OPENAI, fetched_at=now)
    if name in _dead_accounts:
        log.debug("usage_for(%s): refresh token known-dead (400) — skipping without network I/O", name)
        return None
    if fleet_role.is_worker():
        # Spec §6: a worker never fetches; the primary's poller keeps the sample fresh and
        # the pushed view carries it, so serve it whatever its age. No sample yet is
        # "unknown", never None: the poller counts None as a failed read, and enough of
        # those would rotate sessions off an account only the primary can judge.
        with ledger.locked_ledger() as led:
            last = ledger.last_recorded_usage(led, name)
        return last if last is not None else unknown_snapshot(
            provider, fetched_at=datetime.now(timezone.utc))
    cfg = load_config()
    retry_kw = {"max_retries": cfg.retry_max_retries, "max_total_sec": cfg.retry_max_total_sec}
    now = datetime.now(timezone.utc)
    with ledger.locked_ledger() as led:
        cached = ledger.cached_usage(led, name, cfg, now)
        if cached is not None:
            return cached
        # Failure cooldown: after a failed fetch, serve "unknown" without any
        # network I/O (token OR usage endpoint) until the backoff elapses.
        # Synchronous callers like pick_account_detailed otherwise re-fetch a
        # failing account on every probe and can sustain a 429 indefinitely.
        if ledger.usage_fetch_cooldown_active(led, name, time.time()):
            log.debug("usage_for(%s): fetch-failure cooldown active — skipping", name)
            return None

    if not allow_refresh:
        # Read-only path: sync_back first so we pick up the SDK's latest
        # rotation, then attempt usage with whatever is in the slot.  If the
        # token is expired we return None without touching needs-reauth — the
        # live SDK that owns the token will refresh it.
        sync_back(name)
        blob = read_credentials(paths.slot_path(name))
        if not _is_fresh(blob, cfg):
            log.debug("usage_for(%s): token expired, owned by a live session — skipping", name)
            return None
        try:
            u = oauth.fetch_usage(blob["accessToken"], **retry_kw)
        except (oauth.UsageError, oauth.TransientError, oauth.AuthError) as e:
            # A 401 here is worth a WARNING; a throttle / 5xx is routine (#1638).
            log.log(logging.WARNING if isinstance(e, oauth.AuthError) else logging.INFO,
                    "usage_for(%s, allow_refresh=False): usage fetch failed: %s", name, e)
            _note_usage_fetch_failure(name)
            return None
        with ledger.locked_ledger() as led:
            ledger.record_usage(led, name, u, now)
            ledger.set_status(led, name, "ok")
        return u

    # Step 1: ensure the token is valid (may refresh if near-expiry).
    # If the refresh token is already dead, mark needs-reauth immediately — do not retry.
    try:
        blob = acquire_valid_token(name)
    except oauth.TransientError as e:
        # Token endpoint rate-limited (429) or unavailable (5xx). The refresh token
        # is presumed valid — leave status unchanged so a transient throttle can't
        # flip an idle account to needs-reauth.
        log.info("usage_for(%s): transient refresh error, leaving status unchanged: %s", name, e)
        _note_usage_fetch_failure(name)
        return None
    except oauth.AuthError as e:
        # A live setup-token keeps the account usable — don't flip to needs-reauth.
        fb = _setup_token_usage_fallback(name, now, retry_kw)
        if fb is not _NO_SETUP_TOKEN:
            return fb  # type: ignore[return-value]
        log.warning("usage_for(%s): refresh token dead (%s) — marking needs-reauth", name, e)
        _dead_accounts.add(name)
        emit_auth_failure(AuthFailure(
            account=name, status=getattr(e, "status", None), body=getattr(e, "body", None),
            path=path, token_expires_at=_slot_expires_at(name), attempts=1))
        with ledger.locked_ledger() as led:
            ledger.set_status(led, name, "needs-reauth")
            ledger.note_usage_fetch_failure(led, name, time.time())
        _record_health(name, "needs-reauth", detail="refresh token rejected")
        return None

    # Step 2: fetch usage; on 401 do exactly ONE refresh+refetch.
    try:
        u = oauth.fetch_usage(blob["accessToken"], **retry_kw)
    except (oauth.UsageError, oauth.TransientError) as e:
        # Transient usage-endpoint failure (429 / 5xx) or a network blip that
        # exhausted retries. The token is valid — only the usage API is
        # unavailable. Return None (no usage) WITHOUT marking needs-reauth, so
        # callers (the accounts list) degrade gracefully instead of 500-ing the
        # whole dashboard. INFO, not WARNING: a 429 here is routine, handled, and
        # already backed off via the ledger cooldown — a WARNING auto-files an
        # issue per throttle (#1638).
        log.info("usage_for(%s): transient usage error, leaving status unchanged: %s", name, e)
        _note_usage_fetch_failure(name)
        return None
    except oauth.AuthError:
        # Usage endpoint returned 401 — try one refresh.  Distinguish between
        # 400 from the refresh endpoint (dead grant → stop immediately) and a
        # 401 that survives the refresh (creds genuinely rejected on usage).
        _refresh_auth_err: oauth.AuthError | None = None
        slot = blob  # fallback; overwritten below if the guard runs
        refreshed = False
        try:
            with _refresh_guard(name):
                # Re-read under the guard: a sibling thread OR process may have just
                # rotated + persisted. If the slot's access token CHANGED from the
                # one that just 401'd, reuse it rather than refreshing again —
                # refreshing would consume a single-use token we don't need to and
                # could itself draw a false invalid_grant. (A fresh-by-clock token
                # can still 401, so compare the token, not its expiry.)
                slot = read_credentials(paths.slot_path(name))
                if slot.get("accessToken") == blob.get("accessToken"):
                    slot = oauth.refresh_access_token(slot["refreshToken"], slot, **retry_kw)
                    write_credentials(paths.slot_path(name), slot)
                    refreshed = True
        except oauth.AuthError as _re:
            # 400 (or 401) from the token endpoint itself — the refresh grant is dead.
            # Do NOT proceed to a usage fetch with the now-dead token.
            _refresh_auth_err = _re
            _note_slot_refresh(name, rejected=True)
        except (oauth.UsageError, oauth.TransientError) as e:
            log.info("usage_for(%s): transient error after refresh, leaving status unchanged: %s", name, e)
            _note_usage_fetch_failure(name)
            return None

        if _refresh_auth_err is not None:
            # Refresh returned 400/401 — grant is dead; fast-skip future calls too.
            fb = _setup_token_usage_fallback(name, now, retry_kw)
            if fb is not _NO_SETUP_TOKEN:
                return fb  # type: ignore[return-value]
            log.warning(
                "usage_for(%s): refresh token rejected with %s (%s) — marking needs-reauth",
                name, getattr(_refresh_auth_err, "status", "?") or "?", _refresh_auth_err,
            )
            _dead_accounts.add(name)
            emit_auth_failure(AuthFailure(
                account=name,
                status=getattr(_refresh_auth_err, "status", None),
                body=getattr(_refresh_auth_err, "body", None),
                path=path, token_expires_at=_slot_expires_at(name), attempts=2))
            with ledger.locked_ledger() as led:
                ledger.set_status(led, name, "needs-reauth")
                ledger.note_usage_fetch_failure(led, name, time.time())
            _record_health(name, "needs-reauth", detail="usage credentials rejected")
            return None
        if refreshed:
            _note_slot_refresh(name, rejected=False)

        try:
            u = oauth.fetch_usage(slot["accessToken"], **retry_kw)
        except (oauth.UsageError, oauth.TransientError) as e:
            log.info("usage_for(%s): transient error after refresh, leaving status unchanged: %s", name, e)
            _note_usage_fetch_failure(name)
            return None
        except oauth.AuthError as e:
            # 401 survived a successful refresh — usage creds genuinely rejected.
            fb = _setup_token_usage_fallback(name, now, retry_kw)
            if fb is not _NO_SETUP_TOKEN:
                return fb  # type: ignore[return-value]
            log.warning("usage_for(%s): 401 survived a fresh refresh (%s) — marking needs-reauth", name, e)
            _dead_accounts.add(name)
            emit_auth_failure(AuthFailure(
                account=name, status=getattr(e, "status", None), body=getattr(e, "body", None),
                path=path, token_expires_at=_slot_expires_at(name), attempts=2))
            with ledger.locked_ledger() as led:
                ledger.set_status(led, name, "needs-reauth")
                ledger.note_usage_fetch_failure(led, name, time.time())
            _record_health(name, "needs-reauth", detail="usage credentials rejected")
            return None

    with ledger.locked_ledger() as led:
        ledger.record_usage(led, name, u, now)
        ledger.set_status(led, name, "ok")
    return u


def eligible_enabled_accounts(*, require_engine: str | None = AgentEngine.CLAUDE_CODE.value,
                              default_engine: str | None = AgentEngine.CLAUDE_CODE.value,
                              ) -> list[str]:
    """Enabled account names eligible for *require_engine*, ignoring usage state.

    Factored out of ``pick_account_detailed``'s eligibility filter (same
    require_engine/default_engine defaulting) so a caller can ask "does another
    account exist at all for this engine" as a pure configuration question,
    without running the usage-dependent ranking that follows.
    """
    names = _account_names()
    if require_engine is not None:
        # The selector's engine filter is deliberately metadata-driven. Do not
        # infer compatibility from which credential artefact happens to exist:
        # OpenAI accounts have no Claude slot, and a missing map entry must fail
        # closed rather than becoming an optimistic cross-engine candidate.
        entries = {entry.name: entry for entry in account_registry.all_entries()}
        providers = {
            name: entries[name].provider for name in names if name in entries
        }
        engines = {
            name: entries[name].engine for name in names if name in entries
        }
        names = eligible_names(
            names,
            providers=providers,
            engines=engines,
            require_engine=require_engine,
            default_engine=default_engine,
        )
    # Drop disabled accounts up front: they are blocked everywhere (never selected
    # in any fallback tier) and, being paused, must not be polled for usage either.
    with ledger.locked_ledger() as led:
        names = [n for n in names if ledger.is_account_enabled(led, n)]
    return names


def pick_account_detailed(cfg: Config, exclude: set[str] = frozenset(),
                          load: dict[str, float] | None = None,
                          *, reserve: bool = True,
                          soft_exclude: set[str] = frozenset(),
                          require_engine: str | None = AgentEngine.CLAUDE_CODE.value,
                          default_engine: str | None = AgentEngine.CLAUDE_CODE.value,
                          model: str | None = None) -> Picked:
    """Select the best available account.

    Two kinds of exclusion, and the difference between them is the whole point:

    * ``exclude`` is HARD — the caller's own first-hand knowledge, e.g. "this is
      the account that just rate-limited the live session I am rotating away
      from". No fallback tier may relax it. If honouring it leaves nothing
      pickable, that is a genuine ``AllAccountsBusy``, and the caller parks the
      session with an earliest-reset the user can actually read.
    * ``soft_exclude`` is a HINT — quarantine, a time-boxed "it 429'd a minute
      ago" guard that heals on its own. Relaxing it beats starving the session,
      so the fallback drops it as a last resort.

    Conflating the two is what broke rotation on 2026-09-08: the fallback
    dropped the whole exclude set, and the just-rate-limited account was still
    under the 100% ceiling (Anthropic 429s before reported usage reaches 100%,
    and the snapshot is up to 60s stale), so it scored best and was handed
    straight back to the caller. Sessions rotated A→A until the 3-per-300s
    rotation cap parked them as "no usage headroom" — while another account sat
    at 46% weekly.

    ``reserve`` (default True) writes a soft reservation on the picked account so
    a concurrent pick doesn't double-assign it. A READ-ONLY availability probe
    (e.g. "is any account healthy so I can spawn?") MUST pass ``reserve=False``:
    reserving on a check consumes the account's reservation window without
    creating a session, which — when only one account has headroom — starves both
    real spawns and interactive creates for the full reservation TTL.

    ``model`` is the ``QuotaWindow.applies_to_models`` key of the model the session
    will run; None applies every window (conservative).
    """
    names = _account_names()
    providers: dict[str, str] | None = None
    engines: dict[str, str | None] | None = None
    if require_engine is not None:
        # The selector's engine filter is deliberately metadata-driven. Do not
        # infer compatibility from which credential artefact happens to exist:
        # OpenAI accounts have no Claude slot, and a missing map entry must fail
        # closed rather than becoming an optimistic cross-engine candidate.
        entries = {entry.name: entry for entry in account_registry.all_entries()}
        providers = {
            name: entries[name].provider for name in names if name in entries
        }
        engines = {
            name: entries[name].engine for name in names if name in entries
        }
        names = eligible_names(
            names,
            providers=providers,
            engines=engines,
            require_engine=require_engine,
            default_engine=default_engine,
        )
    # Drop disabled accounts up front: they are blocked everywhere (never selected
    # in any fallback tier) and, being paused, must not be polled for usage either.
    with ledger.locked_ledger() as led:
        names = [n for n in names if ledger.is_account_enabled(led, n)]
    # Fan the per-account usage fetch out concurrently rather than serially: each
    # is independent network I/O (oauth.fetch_usage, up to a 15s retry budget on
    # a 429), so a fleet with several accounts otherwise compounds multiple ~15s
    # blocks into a single pick — the backlog runner's tick observed this stalling
    # its daemon's event loop for 12-38s at a time (#2223).
    if names:
        with ThreadPoolExecutor(max_workers=len(names)) as pool:
            usages = dict(zip(names, pool.map(usage_for, names)))
    else:
        usages = {}
    now = datetime.now(timezone.utc)
    now_ts = time.time()
    with ledger.locked_ledger() as led:
        reserved = {n for n in names if ledger.reservation_active(led, n, now_ts)}
        unhealthy = frozenset(n for n in names if ledger.get_status(led, n) == "needs-reauth")
        reserves = ledger.weekly_reserves(led)
        extra_allowed = ledger.extra_usage_allowed(led)
        def _pick(excl, rsv):
            return select_picked(usages, rsv, cfg, now, excl, load or {},
                                 unhealthy, optimistic_fallback=True, reserves=reserves,
                                 extra_usage_allowed=extra_allowed,
                                 providers=providers, engines=engines,
                                 require_engine=require_engine,
                                 default_engine=default_engine,
                                 model=model)
        hard = set(exclude)
        soft = set(soft_exclude) - hard
        try:
            picked = _pick(hard | soft, reserved)
        except AllAccountsBusy as _first_exc:
            if not soft and not reserved:
                raise  # nothing relaxable — the constraint is real, not a hint
            # Tiered fallback: progressively relax the SOFT constraints so a freshly
            # quarantined account or a stale reservation can't starve all new
            # sessions. `hard` is present in every tier — see the docstring.
            #   1. Drop quarantine (the rate-limited account might have reset).
            #   2. Drop the soft reservation (it guards concurrent double-picks, and
            #      is not meant to block sequential spawns when only one account has
            #      headroom).
            _picked = None
            for excl, rsv in [(hard, reserved), (hard | soft, frozenset()),
                              (hard, frozenset())]:
                try:
                    _picked = _pick(excl, rsv)
                    break
                except AllAccountsBusy:
                    pass
            if _picked is None:
                raise _first_exc
            picked = _picked
        if reserve:
            ledger.reserve(led, picked.name, now_ts + cfg.reservation_ttl_sec)
    return picked


def pick_account(cfg: Config, exclude: set[str] = frozenset(),
                 load: dict[str, float] | None = None, *,
                 model: str | None = None) -> str:
    """Pick for the legacy Claude launchers; never cross into Codex accounts."""
    return pick_account_detailed(cfg, exclude, load, model=model).name


def codex_cli_launch_gate(cfg: Config, prog: str) -> int:
    """Fail closed for an ``--engine codex`` request from a synchronous CLI launcher.

    ``ccrun``/``ccmax`` are non-daemon CLI wrappers; the only vetted Codex launch
    surface in this repo is the daemon-supervised ``codex app-server`` (credentials
    reach it only over JSON-RPC stdin — see ``server/codex/process.py``). There is
    no supported way for a bare CLI process to launch Codex without either
    inventing a new credential path or duplicating that orchestration stack, both
    of which #1287's acceptance criteria rule out. This reuses the canonical
    account authority (a read-only probe, ``reserve=False``) to confirm a Codex
    account is configured — for a useful error message — then refuses the launch
    outright. It never falls back to Claude.
    """
    try:
        pick_account_detailed(
            cfg, reserve=False,
            require_engine=AgentEngine.CODEX.value, default_engine=None,
        )
    except AllAccountsBusy as busy:
        when = busy.earliest_reset.astimezone() if busy.earliest_reset else "unknown"
        print(f"{prog}: no codex account available (earliest reset: {when})", file=sys.stderr)
        return 2
    print(
        f"{prog}: engine 'codex' has no supported launch surface here yet — "
        f"run Codex sessions through the {brand.NAME} daemon/web UI instead",
        file=sys.stderr,
    )
    return 3


def sync_back(name: str) -> None:
    """Split the live config-dir creds back into the per-account slot + shared mcp store.

    The slot read-modify-write is serialised with _refresh_guard to prevent a
    race between the driver's sync_back (called via asyncio.to_thread after each
    turn) and the poller's sync_back (called via usage_for(allow_refresh=False)
    in a threadpool) — and, because the guard is cross-process, between the web
    daemon, the edge, and the `ccswitch` CLI.  Without it a sync_back that read a
    STALE config dir could overwrite the slot with an older (consumed) token
    *after* another writer had already persisted the fresh rotated one —
    recreating the needs-reauth bug the caller was trying to fix.

    The config-dir read (split_credentials / read_json) stays OUTSIDE the guard:
    it touches the live cfgdir, not the shared slot, so it does not need
    serialisation and keeping it outside reduces contention.

    A no-op on any worker: it has no slot to write (the slot belongs to the primary).
    """
    if fleet_role.is_worker():
        return
    live_path = paths.account_cfg_dir(name) / ".credentials.json"
    if not live_path.exists():
        return
    # Read the config-dir OUTSIDE the guard (touches live cfgdir only).
    claude_oauth, mcp = split_credentials(read_json(live_path))
    # Serialise the slot read-modify-write so concurrent calls cannot interleave.
    with _refresh_guard(name):
        existing = read_credentials(paths.slot_path(name)) if paths.slot_path(name).exists() else None
        write_credentials(paths.slot_path(name), merge_keep_later(existing, claude_oauth))
    # Merge under the MCP store lock; this account may predate another server login.
    if mcp:
        capture_cfg_mcp(mcp)


def remove_account(name: str) -> None:
    import shutil
    paths.slot_path(name).unlink(missing_ok=True)
    cfg_dir = paths.account_cfg_dir(name)
    if cfg_dir.exists():
        shutil.rmtree(cfg_dir)
    ct = paths.copilot_token_dir(name)
    if ct.exists():
        shutil.rmtree(ct)
    # Drop the ledger entry FIRST, and unconditionally: the health watchdog alerts
    # on ledger status, so a removed account left behind at e.g. needs-reauth
    # alerts forever (2026-07-21: long-deleted primary/secondary paged reauth all
    # day). The credential slot and copilot dir are already gone by this line, so
    # a manifest fault below must not be able to strand that ledger row — hence
    # the ordering, not just the except clause.
    with ledger.locked_ledger() as led:
        led["accounts"].pop(name, None)
    # Drop the manifest entry: the manifest is now what `all_accounts()` reads, so
    # leaving it behind would keep listing an account whose credentials are gone.
    # (Reconcile-on-read is additive only and would never remove it.)
    try:
        account_registry.forget_account(name)
    except account_registry.ManifestNotWritable:
        log.warning("remove_account(%s): runner host cannot edit accounts.json; "
                    "the primary will drop the entry", name)
    except (account_registry.AccountRegistryError, OSError):
        # An unwritable/corrupt manifest or a store-mount fault. The reauth-paging
        # state is already cleared above; re-running `ccswitch accounts remove`
        # (or repairing the manifest) drops the leftover entry.
        log.warning("remove_account(%s): could not drop the accounts.json entry; "
                    "credentials and ledger state are gone, the entry is not",
                    name, exc_info=True)


def _normalized_usage_blob(name: str, acct: dict) -> dict | None:
    """The cached usage blob in the CURRENT (versioned) shape, or None.

    A live ledger still holds pre-versioning entries; decoding and re-encoding
    here means every consumer of ``list_accounts()`` sees one shape and none of
    them has to know the legacy encoding existed.
    """
    blob = acct.get("usage")
    if not blob:
        return None
    try:
        return ledger.usage_from_blob(name, blob).to_dict()
    except (KeyError, TypeError, ValueError):
        log.warning("list_accounts(%s): unreadable cached usage blob", name, exc_info=True)
        return None


def list_accounts() -> list[dict]:
    out = []
    with ledger.locked_ledger() as led:
        for name in _account_names():
            acct = led["accounts"].get(name, {})
            provider = provider_of(name)
            out.append({
                "name": name,
                "status": acct.get("status", "unknown"),
                "usage": _normalized_usage_blob(name, acct),
                "nickname": acct.get("nickname"),
                "provider": provider,
                # Only a Claude (anthropic) account has a browser-login slot.
                "remoteControlLogin": (
                    _slot_status_from(name, acct)
                    if provider == account_registry.PROVIDER_ANTHROPIC else None),
                "weeklyReservePct": ledger.get_weekly_reserve(led, name),
                "allowExtraUsage": ledger.get_allow_extra_usage(led, name),
                "accountDefaults": ledger.get_account_defaults(led, name),
                "enabled": ledger.is_account_enabled(led, name),
            })
    return out


def set_nickname(name: str, nickname: str | None) -> None:
    with ledger.locked_ledger() as led:
        ledger.set_nickname(led, name, nickname)


def set_weekly_reserve(name: str, pct: float | None) -> None:
    with ledger.locked_ledger() as led:
        ledger.set_weekly_reserve(led, name, pct)


def set_allow_extra_usage(name: str, allow: bool) -> None:
    """Opt an account in/out of spending paid extra-usage credits past its ceiling."""
    with ledger.locked_ledger() as led:
        ledger.set_allow_extra_usage(led, name, allow)


def set_account_enabled(name: str, enabled: bool) -> None:
    """Enable/disable an account without deleting it (reversible pause).

    Writes BOTH stores, ledger first. The ledger is operative — the selector and
    every spawn path read ``ledger.is_account_enabled`` — so it must land even if
    the manifest write cannot. The manifest mirror exists so the Codex credential
    authority's authorization sync has a monotonically-revisioned view of the
    flag; a manifest fault degrades that sync (it fails closed on a stale lease)
    rather than leaving the account half-disabled where it matters.
    """
    with ledger.locked_ledger() as led:
        ledger.set_account_enabled(led, name, enabled)
    try:
        account_registry.set_enabled(name, enabled)
    except account_registry.ManifestNotWritable:
        log.warning("set_account_enabled(%s): runner host cannot edit "
                    "accounts.json; the primary owns the mirror", name)
    except (account_registry.AccountRegistryError, OSError):
        log.warning("set_account_enabled(%s): ledger updated but the accounts.json "
                    "mirror did not; Codex authorization sync may lag", name,
                    exc_info=True)


def set_account_defaults(
    name: str,
    *,
    default_model: str | None = None,
    clear_model: bool = False,
    default_permission_mode: str | None = None,
    clear_permission_mode: bool = False,
    model_approval_action: str | None = None,
    clear_model_approval_action: bool = False,
    env_overrides: dict | None = None,
    clear_env_overrides: bool = False,
) -> None:
    """Set or clear per-account spawn defaults in the ledger."""
    with ledger.locked_ledger() as led:
        ledger.set_account_defaults(
            led, name,
            default_model=default_model,
            clear_model=clear_model,
            default_permission_mode=default_permission_mode,
            clear_permission_mode=clear_permission_mode,
            model_approval_action=model_approval_action,
            clear_model_approval_action=clear_model_approval_action,
            env_overrides=env_overrides,
            clear_env_overrides=clear_env_overrides,
        )


def mark_reauthenticated(name: str) -> None:
    """Clear the stale ``needs-reauth`` status after a successful reauth.

    ``install_claude_login`` writes the fresh token to the slot but does not touch the
    ledger, so the stored ``needs-reauth`` status and pre-death cached usage
    would otherwise linger until the cache TTL expires. ``get_accounts`` reads
    the stored status *before* it refreshes usage, so the correction has to be
    synchronous: set ``ok`` and drop the cached usage so the very next fetch
    (which the UI triggers on success) is real and re-affirms the status.
    """
    _dead_accounts.discard(name)
    _scope_gap_warned.discard(name)
    with ledger.locked_ledger() as led:
        ledger.set_status(led, name, "ok")
        ledger.clear_cached_usage(led, name)
        # NOT ``slotRefreshRejected``: a setup-token re-auth leaves a dead slot dead.
        # Only a fresh claude.ai login into the slot clears it (``install_claude_login``).
    # A successful re-auth replaces the credential behind this account, so the
    # non-secret generation counter advances alongside the health record.
    _record_health(name, "ok")
    try:
        account_registry.bump_generation(name)
    except account_registry.AccountRegistryError:
        pass


def add_account(name: str, email: str | None = None) -> None:
    """Capture-on-login: run `claude auth login` against a temp capture dir, then store the creds."""
    from . import auth_login

    print(f"Log in to the '{name}' account in the browser window that opens…")
    extra: list[str] = []
    if email:
        extra = ["--email", email]
    ok = auth_login.capture_login(name, extra_login_args=extra if extra else None)
    if not ok:
        raise RuntimeError("login did not produce credentials; aborting")


# Keys from .claude.json that are safe to share across all accounts.
_CLAUDE_JSON_SHARE_KEYS = ("mcpServers", "projects", "allowedTools")


def _merge_shared_claude_json(source: dict) -> None:
    """Overlay shareable keys from source into store/claude.shared.json (create or update).

    For dict-valued keys (mcpServers), we do a shallow update so that servers from previously
    added accounts are preserved alongside newly added ones.  For non-dict keys (projects,
    allowedTools) the incoming value wins so the shared file reflects the latest state.
    """
    shared_path = paths.shared_claude_json_path()
    existing: dict = read_json(shared_path) if shared_path.exists() else {}
    changed = False
    for key in _CLAUDE_JSON_SHARE_KEYS:
        if key not in source:
            continue
        incoming = source[key]
        if isinstance(incoming, dict) and isinstance(existing.get(key), dict):
            # Merge dicts: preserve existing entries, add/update new ones
            merged = {**existing[key], **incoming}
            if merged != existing[key]:
                existing[key] = merged
                changed = True
        else:
            if existing.get(key) != incoming:
                existing[key] = incoming
                changed = True
    if changed:
        write_json_secure(shared_path, existing)
