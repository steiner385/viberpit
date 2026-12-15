"""Pytest configuration and global guards for the server test suite.

Loaded by pytest before any test module in this package is collected, so the
``write_json_secure`` guard below is in place before tests bind the function via
their (function-local) ``creds.write_json_secure`` imports.
"""
import functools
import importlib
import logging
import os
import tempfile
from pathlib import Path

from server.tests import _run_scratch

# --------------------------------------------------------------------------- #
# Every temp file this suite writes goes under ONE run root (#2993).           #
#                                                                              #
# install() points tempfile and $TMPDIR at <tmp>/vpt-XXXXXXXX before anything  #
# below allocates, so the redirected home, the durable in-memory DBs, helper   #
# scratch, tmp_path and each test's own mkstemp/mkdtemp all land inside it. A  #
# clean exit removes it; a killed run (atexit never runs) is reaped by the     #
# next run, which sees the dead run's flock released. See _run_scratch.py.     #
# --------------------------------------------------------------------------- #
_run_scratch.install()

# --------------------------------------------------------------------------- #
# A suite run from inside a ViberPit session inherits the daemon's namespace  #
# as EMPTY values: every agent CLI's env withholds it that way (#3386,        #
# env_compat.withheld_env — the SDK cannot unset a name). Settings already    #
# reads "" as unset (env_ignore_empty), but the edge's startup guard refuses  #
# to start on an empty secret-shaped name (server/startup_guard.py), so every #
# TestClient lifespan would fail, and a few module-level float()/int() reads  #
# of tuning knobs raise on "". Empty means unset here: pop them.              #
# --------------------------------------------------------------------------- #
def _no_withheld_namespace_names():
    from viberpit import brand
    prefixes = (brand.ENV_PREFIX, brand.LEGACY_ENV_PREFIX)
    for name in [k for k, v in os.environ.items() if not v and k.startswith(prefixes)]:
        os.environ.pop(name, None)


_no_withheld_namespace_names()

# --------------------------------------------------------------------------- #
# The operator's HOME must not leak into tests either (#3033).                #
#                                                                              #
# CI runs on a fresh, empty runner HOME; a dev box's HOME holds a live         #
# ~/.claude. `paths.shared_base()` falls back to it whenever CLAUDE_CONFIG_DIR #
# is unset, so every transcript lookup globbed the real ~/.claude/projects     #
# (1700+ dirs on rocky, seconds per call) and timing-sensitive tests failed    #
# locally only. Point HOME at a throwaway dir inside the run root, as CI       #
# effectively has.                                                             #
#                                                                              #
# The REAL home is recorded first, in the environment, because xdist workers   #
# re-import this module with the already-redirected HOME inherited: the        #
# production guards below (_REAL_HOME / _REAL_STORE) and the host-wide test    #
# slot dir must keep naming the operator's real paths, never the temp one.     #
# --------------------------------------------------------------------------- #
_OPERATOR_HOME_ENV = "VIBERPIT_TESTS_OPERATOR_HOME"
_OPERATOR_HOME = Path(os.environ.setdefault(_OPERATOR_HOME_ENV, str(Path.home())))
# The resource guard's default slot dir is ~/.cache/viberpit/test-slots; pin it
# to the REAL one so concurrent runs still share (and queue on) the same slots.
os.environ.setdefault("VIBERPIT_TEST_SLOT_DIR",
                      str(_OPERATOR_HOME / ".cache" / "viberpit" / "test-slots"))
if Path.home() == _OPERATOR_HOME:
    os.environ["HOME"] = tempfile.mkdtemp(prefix="viberpit-tests-home-")


# --------------------------------------------------------------------------- #
# Production isolation — redirect ALL ViberPit state to a per-session temp dir #
# BEFORE any test module is collected.                                         #
#                                                                              #
# `paths.root()` reads VIBERPIT_HOME and `server.config.Settings` reads        #
# VIBERPIT_DB_URL lazily, BOTH defaulting to the REAL ~/.claude-accounts when  #
# unset. Only ~20 of ~80 test files set VIBERPIT_HOME themselves, so the rest  #
# silently resolved to the live store: reading/writing the real ledger.json    #
# and ccswitch.db. That is how a reauth test stamped `needs-reauth` onto the   #
# real `primary` account and how phantom `alpha`/`dave` rows reached prod.     #
#                                                                              #
# Setting both env vars here — at import, before collection — makes production #
# UNREACHABLE by default: the value any test sees at session start is a temp   #
# dir, never the real store. Tests that need their own isolated home still     #
# override VIBERPIT_HOME via `patch.dict()` within their own scope (and even   #
# their restore falls back to this temp dir, not to ~/.claude-accounts).       #
#                                                                              #
# Each var is redirected independently iff it is unset or points at the real   #
# store, so a harness that already isolates one or both is left untouched.     #
# --------------------------------------------------------------------------- #
_REAL_HOME = (_OPERATOR_HOME / ".claude-accounts").resolve()


def _db_is_production(db: str | None) -> bool:
    """True if ``db`` (a VIBERPIT_DB_URL) could be the PRODUCTION database.

    The redirect below rewrites VIBERPIT_DB_URL to a throwaway SQLite file
    whenever this returns True, so it must err on the side of "yes, prod".

    - ``None`` — unset; ``server.config.Settings`` would default to the real
      store → production.
    - In-memory SQLite — ephemeral, never production.
    - File SQLite — production only if it IS the real ``~/.claude-accounts``
      store (a tmp-dir file is a test's own isolated DB).
    - Any networked URL (Postgres, …) — production UNLESS the *database name*
      contains "test". This mirrors the ``pg_url`` guard's naming convention
      and is the case the original ``str(_REAL_HOME) in db`` check missed once
      production moved from a SQLite file to Postgres: the prod URL contains no
      filesystem path, so it was silently classified non-prod and the whole
      suite ran against live Postgres.
    """
    if db is None:
        return True
    if db.startswith("sqlite"):
        if ":memory:" in db:
            return False
        return str(_REAL_HOME) in db
    from urllib.parse import urlsplit
    db_name = urlsplit(db).path.lstrip("/")
    return "test" not in db_name.lower()


def _archive_home_is_production(archive: str | None) -> bool:
    """True if ``archive`` (a VIBERPIT_ARCHIVE_HOME) is a production location.

    ``paths.archive_dir()`` reads this env var and, when unset, falls back to
    ``$VIBERPIT_HOME/archive``. A dev/deploy shell exports it at the real
    archive disk (e.g. ``/mnt/hdd-storage/ccswitch-archives``); inherited into
    a test process it overrides the per-test ``$VIBERPIT_HOME/archive`` and
    points archive/unarchive at the live archive tree. A test's OWN isolated
    archive lives under the system temp dir (``tmp_path``), so treat anything
    outside it as production. Unset is fine — it means "use the fallback".
    """
    if archive is None:
        return False
    return not str(Path(archive).resolve()).startswith(str(_run_scratch.SYSTEM_TMP))


def _first_set(*names: str) -> str | None:
    """The first of ``names`` (prefix priority order) that is actually set."""
    return next((os.environ[n] for n in names if n in os.environ), None)


def _redirect_state_off_production():
    # This module body runs at collection, before `import server` has ever run
    # the entrypoint mirror (server/__init__.py) — so a value present under only
    # one prefix is not yet mirrored to the other. Read both prefixes ourselves,
    # and when we redirect, set both, so a read of either name downstream (this
    # function's own _first_set() calls below, or the real mirror once it does
    # run) sees the safe value.
    home = _first_set("VIBERPIT_HOME", "CCSWITCH_HOME")
    db = _first_set("VIBERPIT_DB_URL", "CCSWITCH_DB_URL")
    archive = _first_set("VIBERPIT_ARCHIVE_HOME", "CCSWITCH_ARCHIVE_HOME")
    # The startup janitor uses repo_root, independently of the account store.
    # Its empty test session registry cannot protect real sessions' worktrees.
    # Fence both prefixes: a later entrypoint mirror must not restore a live root.
    repo_vars = ("CCSWITCH_REPO_ROOT", "VIBERPIT_REPO_ROOT")
    unsafe_repo_vars = [
        name for name in repo_vars
        if not os.environ.get(name)
        or not Path(os.environ[name]).expanduser().resolve().is_relative_to(
            _run_scratch.SYSTEM_TMP
        )
    ]
    home_is_prod = home is None or Path(home).resolve() == _REAL_HOME
    db_is_prod = _db_is_production(db)
    archive_is_prod = _archive_home_is_production(archive)
    if not home_is_prod and not db_is_prod and not archive_is_prod and not unsafe_repo_vars:
        return  # caller already isolated everything — respect it

    session_home = Path(tempfile.mkdtemp(prefix="viberpit-tests-"))
    if unsafe_repo_vars:
        # Preserve an explicitly isolated harness root, including new-prefix-only
        # configuration; otherwise allocate an empty root owned by this run.
        repo_root = next(
            (os.environ[name] for name in repo_vars if name not in unsafe_repo_vars),
            str(session_home / "repos"),
        )
        Path(repo_root).mkdir(parents=True, exist_ok=True)
        for name in unsafe_repo_vars:
            os.environ[name] = repo_root
    if home_is_prod:
        for name in ("VIBERPIT_HOME", "CCSWITCH_HOME"):
            os.environ[name] = str(session_home)
    if db_is_prod:
        db_url = f"sqlite+aiosqlite:///{session_home / 'ccswitch.db'}"
        for name in ("VIBERPIT_DB_URL", "CCSWITCH_DB_URL"):
            os.environ[name] = db_url
    if archive_is_prod:
        # Unset (not redirect): archive_dir() then falls back to
        # $VIBERPIT_HOME/archive, tracking each test's own (isolated)
        # VIBERPIT_HOME, which per-test patch.dict overrides freely.
        for name in ("VIBERPIT_ARCHIVE_HOME", "CCSWITCH_ARCHIVE_HOME"):
            os.environ.pop(name, None)


_redirect_state_off_production()


# --------------------------------------------------------------------------- #
# A real sessiond endpoint on the dev/deploy box must not leak into tests.    #
#                                                                              #
# create_app() (server/app.py) treats VIBERPIT_SESSIOND_ENDPOINT or _SOCKET   #
# as an explicit request for remote mode and reads it BEFORE ever probing     #
# DEFAULT_SOCKET_PATH — the _no_ambient_session_daemon fixture below patches  #
# only that probe, so it can't help once an explicit endpoint is set. A host  #
# actually running the daemon (e.g. the deploy box) exports the real value —  #
# https://<host>:9443 plus its mTLS client cert paths — so importing this     #
# package there makes create_app() try to build a real client TLS context.    #
# Missing/mismatched cert vars raise TLSConfigError; present ones would just  #
# as wrongly point the whole suite at a live production daemon. Either way,   #
# every module that builds an app (most do, many at call time inside a test)  #
# fails or misbehaves — this is what turned into ~700 failures across        #
# unrelated files the one time it went unnoticed (2026-09-23).               #
#                                                                              #
# env_compat.mirror_legacy_env() (server/__init__.py, run before this module  #
# body) has already copied the legacy prefix onto the current one once per    #
# process, so clearing only one prefix leaves the mirror's copy behind under   #
# the other name — pop both. A test that wants real remote mode sets these     #
# itself (monkeypatch/patch.dict, scoped to that test), same as isolated_db    #
# does for VIBERPIT_DB_URL, so this eager pop never needs a module-prefix      #
# exemption list the way _no_ambient_session_daemon does.                     #
#                                                                              #
# This scrub runs once, at import. Its per-test twin is _reset_runner_role     #
# (below): fleet_role.is_worker() now also gates account discovery (a worker   #
# reads accounts from the manifest only), so a role or .runner-view sentinel  #
# leaking out of one test turns a later test's slot-seeded account into "not  #
# in the account manifest".                                                   #
# --------------------------------------------------------------------------- #
_SESSIOND_VAR_SUFFIXES = (
    "SESSIOND_ENDPOINT", "SESSIOND_SOCKET", "SESSIOND_HOST", "SESSIOND_PORT",
    "SESSIOND_CLIENT_CERT", "SESSIOND_CLIENT_KEY", "SESSIOND_CLIENT_CA",
    "SESSIOND_CLIENT_ALLOWLIST",
    "SESSIOND_TLS_CERT", "SESSIOND_TLS_KEY", "SESSIOND_TLS_CA",
    "DAEMON_ROLE",
)


def _no_ambient_remote_daemon_config():
    for prefix in ("CCSWITCH_", "VIBERPIT_"):
        for suffix in _SESSIOND_VAR_SUFFIXES:
            os.environ.pop(prefix + suffix, None)


_no_ambient_remote_daemon_config()


# --------------------------------------------------------------------------- #
# A real Claude account must not leak into tests either (#3033).               #
#                                                                              #
# A suite run from inside a ViberPit session inherits that session's live     #
# CLAUDE_CONFIG_DIR. Helpers that read it (compose_nudge, the title/refiner    #
# helpers, …) treat a set dir as "an account is logged in" and spawn a REAL    #
# Claude CLI call on it: ~100 s per test on the operator's quota, and timing   #
# assertions that CI — where the variable is unset and the helper declines     #
# deterministically — never sees fail. Pop it at import, before collection; a  #
# test that needs a config dir sets its own via monkeypatch / patch.dict.      #
# --------------------------------------------------------------------------- #
def _no_ambient_claude_account():
    os.environ.pop("CLAUDE_CONFIG_DIR", None)


_no_ambient_claude_account()


# --------------------------------------------------------------------------- #
# Helper scratch config dirs must not land in the developer's real ~/.cache.  #
#                                                                             #
# account_auth.helper_env() mirrors an account config dir into                #
# scratch_config.scratch_root() (#1005). Left at its default that is          #
# ~/.cache/ccswitch/helper-cfg on the dev box, so any test that builds a      #
# helper env would litter it (and share torn-read markers across runs).       #
# Anchor it under the system temp dir; test_helper_scratch_config.py          #
# monkeypatches its own per-test value on top.                                #
# --------------------------------------------------------------------------- #
if not os.environ.get("VIBERPIT_HELPER_SCRATCH_ROOT"):
    _scratch_root = Path(tempfile.mkdtemp(prefix="viberpit-tests-scratch-"))
    os.environ["VIBERPIT_HELPER_SCRATCH_ROOT"] = str(_scratch_root)


# --------------------------------------------------------------------------- #
# The D-23 sandbox temp parent (#3367) defaults to the host's /var/tmp/vpsbx,  #
# which the daemon's startup sweep empties: a test must never create or sweep  #
# the live one. Short (the CLI's 44-byte limit), per process, and not yet    #
# existing, so ViberPit creates it with its marker like a real host's.         #
# --------------------------------------------------------------------------- #
os.environ["VIBERPIT_SANDBOX_TMP_PARENT"] = os.path.join(
    tempfile.mkdtemp(prefix="v", dir="/tmp"), "p")


# --------------------------------------------------------------------------- #
# Auth env must not leak from the dev machine into tests.                      #
#                                                                              #
# A developer box runs with VIBERPIT_TAILNET_ALLOWLIST set to the owner's own  #
# identity (and a non-loopback VIBERPIT_HOST). get_settings() reads both fresh  #
# (uncached), so verify_identity() rejects the tests' synthetic identities      #
# (e.g. wstest@example.com) — WS/HTTP handshakes close 1008/401 — and the boot  #
# gate refuses an empty allowlist on a non-loopback bind. The suite then passes #
# in CI (env unset) but fails locally. Establish the same permissive baseline   #
# ~25 test files already set individually: VIBERPIT_DEV=1 + empty allowlist =    #
# "any identity passes". Tests that exercise the allowlist / boot gate override  #
# this explicitly via monkeypatch / patch.dict(clear=True).                      #
os.environ["VIBERPIT_TAILNET_ALLOWLIST"] = ""
os.environ["VIBERPIT_DEV"] = "1"

# Remote Control is on by default in production: every Claude spawn sends the CLI a
# `remote_control` control request, which on a real binary registers an environment
# with claude.ai. No test may do that by accident, and the extra request would also
# consume replies a test scripted on a fake control channel. Off for the suite;
# test_remote_control.py turns it on where it is the thing under test.
os.environ["VIBERPIT_REMOTE_CONTROL_ENABLED"] = "false"
# Remote sessions read claude.ai's sessions API with an account's login: never by
# accident from a test (the default is already off; a live shell may set it).
# test_remote_sessions.py injects its own enabled() where it is the thing under test.
os.environ["VIBERPIT_REMOTE_SESSIONS_ENABLED"] = "false"


# --------------------------------------------------------------------------- #
# TestClient peers must look like the deployed topology.                       #
#                                                                              #
# `tailscale serve` terminates the tailnet connection and proxies to the edge's #
# loopback bind, so in production the peer asserting Tailscale-User-Login is    #
# ALWAYS 127.0.0.1 — which is why only a trusted peer may assert that header    #
# (server/auth/identity.py). Starlette defaults TestClient to                   #
# client=("testclient", 50000): an address that cannot exist in production and  #
# is not entitled to assert an identity. Left alone, the ~88 suites that send   #
# the header would all authenticate over a path the real deployment never uses. #
#                                                                              #
# Patch the default at import (before collection) rather than via a fixture —   #
# several test modules build their TestClient at module scope, which a fixture  #
# would be too late to affect. A test that wants an untrusted peer passes       #
# client=(...) explicitly and this leaves it alone.                            #
# --------------------------------------------------------------------------- #
import starlette.testclient as _starlette_testclient  # noqa: E402

_orig_testclient_init = _starlette_testclient.TestClient.__init__


@functools.wraps(_orig_testclient_init)
def _testclient_init_loopback_peer(self, *args, **kwargs):
    kwargs.setdefault("client", ("127.0.0.1", 50000))
    return _orig_testclient_init(self, *args, **kwargs)


_starlette_testclient.TestClient.__init__ = (  # type: ignore[method-assign]
    _testclient_init_loopback_peer
)


# --------------------------------------------------------------------------- #
# A live session daemon on the dev box must not leak into tests.              #
#                                                                             #
# create_app() (when a test doesn't inject an orchestrator) probes the        #
# DEFAULT_SOCKET_PATH. On a machine actually running ViberPit, that socket    #
# exists → create_app either flips to remote mode or hard-fails with          #
# "refusing in-process fallback" (the split-brain guard). CI has no daemon,   #
# so those tests pass there but fail locally. Point the default socket at a   #
# path that cannot exist, so the ambient probe reports "no daemon on this     #
# host" (the CI/in-process default).                                          #
#                                                                             #
# We patch the PATH, not _daemon_present/_daemon_compatible: the latter       #
# compose (_daemon_compatible calls _daemon_present internally), so stubbing  #
# them breaks tests that probe a real socket they serve themselves            #
# (test_remote_default). Redirecting only the default path leaves the real    #
# functions intact for any explicit endpoint a test provides. Tests that      #
# exercise remote mode set VIBERPIT_SESSIOND_SOCKET explicitly, bypassing     #
# the default-path branch entirely.                                           #
import pytest


# Test modules that exercise the daemon/IPC layer itself assert on the real
# DEFAULT_SOCKET_PATH (value, precedence, live-socket probing), so the redirect
# below must NOT apply to them. They manage their own daemon/socket state.
# test_hostpaths asserts server.ipc.paths.DEFAULT_SOCKET_PATH `is` the
# server.hostpaths.SESSIOND_SOCKET string it aliases — an identity check the
# monkeypatch below would defeat.
_DAEMON_LAYER_MODULE_PREFIXES = ("test_ipc_", "test_remote_", "test_daemon_",
                                 "test_hostpaths")  # exact module; identity test on ipc_paths.DEFAULT_SOCKET_PATH


@pytest.fixture(autouse=True)
def _no_ambient_session_daemon(request, monkeypatch):
    modname = request.node.module.__name__.rsplit(".", 1)[-1]
    if modname.startswith(_DAEMON_LAYER_MODULE_PREFIXES):
        return
    import server.ipc.paths as _paths
    monkeypatch.setattr(
        _paths, "DEFAULT_SOCKET_PATH", "/nonexistent/viberpit-tests-no-daemon.sock",
        raising=False,
    )


# A test that starts a real SessionOrchestrator and drives an automation loop
# (backlog runner e2e, pr-doctor, ...) would otherwise have
# SessionOrchestrator._automation_create_session try a REAL loopback HTTP call to
# 127.0.0.1:<port> (server/sessions/internal_dispatch.py) on every automation
# spawn. On a dev box actually running ViberPit that is a live production edge —
# the exact ambient-daemon risk _no_ambient_session_daemon above guards against,
# just one layer up (HTTP rather than the UDS/RPC socket). Default the feature off
# for every test; the handful that exercise it explicitly set the env var
# themselves within the test body (get_settings() is uncached, so that always
# wins for its duration — see the DB-URL note on `isolated_db` for the same trick).
_INTERNAL_DISPATCH_TEST_MODULES = (
    "test_internal_dispatch", "test_internal_sessions_api",
    "test_automation_create_session_routing", "test_internal_token",
)


@pytest.fixture(autouse=True)
def _no_ambient_automation_host_routing(request, monkeypatch):
    modname = request.node.module.__name__.rsplit(".", 1)[-1]
    if modname in _INTERNAL_DISPATCH_TEST_MODULES:
        return
    monkeypatch.setenv("VIBERPIT_AUTOMATION_HOST_ROUTING_ENABLED", "false")


# Every test DB starts with an empty `automation` table, which is exactly what a
# fresh install looks like — so ensure_rows (run by every app lifespan) would give
# each one the recommended modes, enabled, and every TestClient test would run the
# backlog runner, pm-sync, PR Doctor ... against fakes that never expected them.
# Tests run as an existing install by default: rows start disabled, as they always
# have. A test of the fresh-install defaults sets the flag back to True itself.
@pytest.fixture(autouse=True)
def _automation_rows_start_disabled(monkeypatch):
    from server.automations.registry import registry
    monkeypatch.setattr(registry, "seed_recommended_on_fresh_install", False)


@pytest.fixture(autouse=True)
def _reset_helper_call_breakers():
    # The background-helper backoff/circuit-breaker (server.sessions.helper_call)
    # keeps process-global per-account state. Reset it around every test so a
    # rate-limit/auth failure in one test can't leave a lane open and skip a
    # later test's helper call, which would surface as an order-dependent flake.
    from server.sessions import helper_call
    helper_call.reset_breakers()
    yield
    helper_call.reset_breakers()


@pytest.fixture(autouse=True)
def _reset_gh_credential_health():
    # Same hazard as the breakers above, one layer down: the gh_credential
    # module keeps a process-global latch for "this host's gh credential is
    # unauthenticated" (#2052), and any test whose fake gh returns a 401 would
    # otherwise leave every LATER test on that xdist worker having its gh calls
    # suppressed — an order-dependent failure that looks nothing like its cause.
    from viberpit import gh_credential
    gh_credential.host_health().reset()
    yield
    gh_credential.host_health().reset()


@pytest.fixture(autouse=True)
def _no_real_github_user_lookups(monkeypatch):
    # #3147: saving a policy binds each trusted user login to its GitHub id, and the
    # edge lifespan re-saves stored policies that still hold bare logins. Left real,
    # any test that seeds ``trusted_authors: ["tony"]`` and enters a TestClient would
    # ask GitHub who "tony" is and rewrite its own fixture in the background. Every
    # lookup fails like an outage instead; a test that wants a binding passes
    # ``resolve_user_id=`` or patches this attribute itself.
    from server.pm import github_identity

    async def _refuse(login: str) -> int | None:
        raise github_identity.GitHubLookupError(
            f"GitHub user lookups are disabled in tests (asked for {login!r})")
    monkeypatch.setattr(github_identity, "resolve_github_user_id", _refuse)


@pytest.fixture(autouse=True)
def _reset_self_tailscale_ips_cache():
    # Third instance of the same hazard: server.auth.identity memoises this node's
    # own tailnet addresses (#2134) for minutes to keep a `tailscale status` spawn
    # off the per-request path. Any test that stubs subprocess.run would otherwise
    # leave its fake verdict latched for every LATER test on the worker — which is
    # exactly how two auth tests came to pass or fail purely on ordering.
    from server.auth import identity
    identity.reset_self_ips_cache()
    yield
    identity.reset_self_ips_cache()


@pytest.fixture(autouse=True)
def _testclient_peer_is_the_serve_hop(monkeypatch):
    # Same topology as the TestClient patch above: the 127.0.0.1:50000 peer stands for
    # `tailscale serve` relaying a person on another tailnet device. No such socket or
    # device exists in a test, so without this every human-only gate would see a local
    # process (#2980) and fail closed. test_local_identity_assertion.py restores the real
    # attestation and drives it through /proc and header fakes.
    from server.auth import identity
    monkeypatch.setattr(identity, "attested_front_end_hop", lambda _conn: True)


@pytest.fixture(autouse=True)
def _reset_untrusted_identity_header_throttle():
    # Fourth instance of the same hazard: server.auth.identity throttles the
    # untrusted-identity-header WARNING per peer IP (#1483) so one misconfigured
    # peer's flood doesn't bury the auto-error sink. Left un-reset, an earlier
    # test's peer would still be inside the window when a LATER test asserts the
    # same peer's first occurrence warns.
    from server.auth import identity
    identity._UNTRUSTED_IDENTITY_HEADER_LOG.clear()
    yield
    identity._UNTRUSTED_IDENTITY_HEADER_LOG.clear()


@pytest.fixture(autouse=True)
def _gh_unreachable_blip_gate_off(monkeypatch):
    # host_failures demotes a sub-N-minute "unreachable" (#2742) or "rate-limited"
    # (#3789) blip to INFO. Tests that assert the collapsed WARNING want first-sighting
    # behaviour, so both windows are 0 by default; the gate's own tests set them back.
    from server.github import host_failures
    monkeypatch.setenv("VIBERPIT_GH_UNREACHABLE_WARN_AFTER_S", "0")
    monkeypatch.setenv("VIBERPIT_GH_RATE_LIMITED_WARN_AFTER_S", "0")
    host_failures._note_reachable()
    yield
    host_failures._note_reachable()


def _clear_runner_role_state():
    """Drop every worker-role signal and runner singleton a test may have left behind."""
    from viberpit.env_compat import LEGACY_PREFIX, NEW_PREFIX
    for prefix in (NEW_PREFIX, LEGACY_PREFIX):
        os.environ.pop(prefix + "DAEMON_ROLE", None)
    try:
        from viberpit import credential_envelope, fleet_role, ledger_journal, store_view
    except ImportError:
        return
    try:
        fleet_role.sentinel_path().unlink()
    except (FileNotFoundError, NotADirectoryError):
        pass
    store_view.reset_runner_store_view()
    ledger_journal.reset_runner_journal()
    credential_envelope.reset_runner_store()


@pytest.fixture(autouse=True)
def _reset_runner_role():
    # Sixth instance of the same hazard, and the per-test twin of the import-time
    # _no_ambient_remote_daemon_config scrub: fleet_role.is_worker() (VIBERPIT_DAEMON_ROLE
    # =worker OR a .runner-view sentinel under paths.root()) now makes
    # accounts._anthropic_account_names() read the manifest only, so a role or sentinel a
    # test leaks makes a LATER test's slot-seeded account "not in the account manifest"
    # (test_api.py, order-dependent). Cleared before and after each test, so neither an
    # earlier test's leftovers nor this test's own reach another test. The runner
    # singletons (store view, ledger journal, envelope stores) are dropped with it.
    _clear_runner_role_state()
    yield
    _clear_runner_role_state()


# --- orchestrator-seam leak guard ----------------------------------------------- #
# A fixture that ``patch(...).start()``s ``server.sessions.orchestrator.select_account``
# / ``compose`` / ``configdir.trust_project`` and only ``stop()``s after an awaited
# teardown leaks the MagicMock for the rest of the xdist worker when that teardown
# raises; later tests then get account "alpha" from a stub (HTTP 500 "not in the
# account manifest"). The fixtures are fixed, this guard repairs and NAMES any future
# leaker so the red points at the culprit instead of the victim.
_SEAM_ORIGINALS: dict[str, object] = {}
_PREVIOUS_TEST_NODEID = "<no previous test>"
_seam_log = logging.getLogger(__name__)
# (seam label, nodeid of the test that leaked it) for every repair this process made.
SEAM_REPAIRS: list[tuple[str, str]] = []


def _orchestrator_seams():
    """(label, owner module, attribute, getter for the real original) per guarded seam."""
    import sys
    orch = sys.modules.get("server.sessions.orchestrator")
    selection = sys.modules.get("server.sessions.selection")
    configdir = sys.modules.get("viberpit.configdir")
    if orch is None:
        return []
    seams = []
    if selection is not None:
        seams.append(("select_account", orch, "select_account", selection.select_account))
    if configdir is not None:
        seams.append(("compose", orch, "compose", configdir.compose))
        seams.append(("configdir.trust_project", configdir, "trust_project", None))
    return seams


def _is_mock(obj) -> bool:
    from unittest import mock
    return isinstance(obj, mock.NonCallableMock)


def _repair_leaked_orchestrator_seams() -> None:
    for label, owner, attr, real in _orchestrator_seams():
        current = getattr(owner, attr)
        if not _is_mock(current):
            _SEAM_ORIGINALS.setdefault(label, current)
            continue
        original = real if real is not None else _SEAM_ORIGINALS.get(label)
        _seam_log.warning(
            "conftest: repaired a leaked patch on server.sessions.orchestrator.%s "
            "left by %s%s", label, _PREVIOUS_TEST_NODEID,
            "" if original is not None else " (original unknown; not restored)")
        SEAM_REPAIRS.append((label, _PREVIOUS_TEST_NODEID))
        if original is not None:
            setattr(owner, attr, original)


@pytest.fixture(autouse=True)
def _guard_orchestrator_seams(request):
    global _PREVIOUS_TEST_NODEID
    _repair_leaked_orchestrator_seams()
    yield
    _PREVIOUS_TEST_NODEID = request.node.nodeid


@pytest.fixture(autouse=True)
def _reset_github_app_auth_singletons():
    # Fifth instance of the same hazard: server.github.app_auth keeps a
    # module-level signer/registry/token-source cache (#1023). A test that drives
    # the facade with a stub REST seam (e.g. one raising GhAppError("boom")) would
    # otherwise leave that registry behind, and a LATER test reaching
    # installation_repos() through the registered git-provider seam reuses it
    # instead of building a fresh one — failing only in full-suite ordering.
    from server.github import app_auth
    app_auth.reset()
    yield
    app_auth.reset()


@pytest.fixture(autouse=True)
def _no_live_pr_reads(monkeypatch):
    # PR Doctor re-reads a PR live from GitHub right before a session-fix dispatch
    # (#2912/#2920). No test may reach the network for it: answer "live read
    # unavailable", which fails open to the snapshot decision every PR Doctor test
    # was written against. The gate's own tests stub the seam per instance.
    from server.sessions.orchestrator import SessionOrchestrator

    async def _unavailable(self, repo, number):
        return None
    _unavailable.__wrapped__ = SessionOrchestrator._live_pr  # type: ignore[attr-defined]
    monkeypatch.setattr(SessionOrchestrator, "_live_pr", _unavailable)

    # The completion gate re-reads its linked PRs live before nudging (#2982/#2994)
    # and HOLDS when it cannot, so "unavailable" would silence every nudge test.
    # Answer "GitHub agrees with the cache" instead; the re-read's own tests stub
    # `_live_pr` and call the real seam via __wrapped__.
    async def _agrees(self, facts):
        return facts
    _agrees.__wrapped__ = SessionOrchestrator._completion_live_pr_facts  # type: ignore[attr-defined]
    monkeypatch.setattr(SessionOrchestrator, "_completion_live_pr_facts", _agrees)


@pytest.fixture
def pr_authors_trusted(monkeypatch):
    """Treat every PR's mirrored author as trusted (``dispatch_trust.untrusted_prs``).

    PR Doctor refuses to hand an untrusted or unmirrored PR to an agent; tests of its
    OTHER behaviour (ownership, jobs, consolidation, engines) seed no mirrored PRs and
    opt in here. The trust gate itself is pinned by ``test_pr_doctor_trust.py``."""
    async def _none(_db, _repo, _numbers):
        return []
    monkeypatch.setattr("server.pm.dispatch_trust.untrusted_prs", _none)


@pytest.fixture
def refs_trusted(monkeypatch):
    """Treat every issue ref as trusted (``dispatch_trust.untrusted_refs``) for tests of
    manual/pending dispatch behaviour OTHER than author trust (pinned in
    ``test_backlog_dispatch.py``)."""
    async def _none(_db, _refs):
        return []
    monkeypatch.setattr("server.pm.dispatch_trust.untrusted_refs", _none)


@pytest.fixture
def isolated_db(tmp_path, monkeypatch):
    """Fresh per-test DB under tmp_path — kills cross-file order dependence (#728).

    Bare ``await init_db()`` re-resolves VIBERPIT_DB_URL on every call (settings
    are uncached), so tests that relied on it shared the per-session redirect DB
    above with every other bare caller on their worker — visible rows depended
    on which files ran before them. Pointing the env var at a private file makes
    all existing bare call sites land here, and the eager init gives tests that
    never call init_db themselves a schema to talk to. Opt in by name, or via a
    module-local autouse wrapper in files whose every test needs it.
    """
    import asyncio

    from server.db import init_db

    url = f"sqlite+aiosqlite:///{tmp_path / 'test.db'}"
    monkeypatch.setenv("VIBERPIT_DB_URL", url)
    asyncio.run(init_db(url))
    return url


# Enable asyncio mode for all tests in this package
def pytest_configure(config):
    config.addinivalue_line(
        "markers", "asyncio: mark test as async"
    )
    config.addinivalue_line(
        "markers",
        "slow: real-time waits (watchdog timers, subprocess spawns) — excluded from "
        "the fast local default (`pytest -m 'not slow'`), always run in CI (#823)",
    )
    # Host-resource guard (xdist controller only): clamp -n to MemAvailable and
    # take a host-local flock test slot before workers spawn. See the module.
    from server.tests import _resource_guard
    _resource_guard.configure(config)


def pytest_unconfigure(config):
    from server.tests import _resource_guard
    _resource_guard.unconfigure(config)


# --------------------------------------------------------------------------- #
# Real-store write guard — structural fix for the recurring phantom "alpha"    #
# account leak (PR #98, and the test-store-leak trap that kept reappearing).   #
#                                                                              #
# `paths.slot_path()` reads VIBERPIT_HOME lazily at call time, defaulting to   #
# the user's REAL ~/.claude-accounts. A test that seeds a credential via       #
# `write_json_secure(paths.slot_path(name), ...)` BEFORE entering its          #
# `with patch.dict(os.environ, {"VIBERPIT_HOME": tmp})` block writes a fake    #
# `*.cred.json` into the real store. Account discovery globs                   #
# `store/*.cred.json`, so the live usage poller then picks it up, fails auth,  #
# and stamps needs-reauth into the real ledger — a phantom account that        #
# reappears every test run.                                                    #
#                                                                              #
# `write_json_secure` is the SOLE store-write primitive in the codebase, so    #
# wrapping it here turns a silent production-state corruption into an          #
# immediate, loud test failure that points at the exact fix.                   #
# --------------------------------------------------------------------------- #
_REAL_STORE = (_OPERATOR_HOME / ".claude-accounts").resolve()


def _install_real_store_write_guard():
    import viberpit.creds as _creds

    _orig = _creds.write_json_secure

    # Already guarded (e.g. conftest re-imported) — leave it alone.
    if getattr(_orig, "_is_real_store_guard", False):
        return

    def _guarded_write_json_secure(path, data):
        resolved = Path(path).resolve()
        if resolved == _REAL_STORE or _REAL_STORE in resolved.parents:
            raise RuntimeError(
                f"Test attempted to write {resolved} under the REAL account store "
                f"{_REAL_STORE}.\n"
                "VIBERPIT_HOME is unset or not pointed at a temp dir, "
                "so this write would leak a phantom account into ~/.claude-accounts "
                "(see PR #98 / the test-store-leak trap).\nMove the seeding INSIDE the "
                "`with patch.dict(os.environ, {'VIBERPIT_HOME': tmp}):` block (or use "
                "temp_env()) so paths.slot_path() resolves to the temp store."
            )
        return _orig(path, data)

    _guarded_write_json_secure._is_real_store_guard = True

    # Rebind every reference: the `creds` module attribute (picked up by tests'
    # function-local imports) plus the src modules that captured it at import
    # time via `from .creds import write_json_secure`.
    for _modname in (
        "viberpit.creds",
        "viberpit.configdir",
        "viberpit.auth_login",
        "viberpit.accounts",
    ):
        try:
            _m = importlib.import_module(_modname)
        except Exception:
            continue
        if getattr(_m, "write_json_secure", None) is _orig:
            _m.write_json_secure = _guarded_write_json_secure


_install_real_store_write_guard()


# --------------------------------------------------------------------------- #
# Real-worktree destruction guard — backstop for the repo_root fence (#1014).  #
#                                                                              #
# The repo-root env fence above points the janitor at a temp dir, so the       #
# startup sweep normally walks an empty throwaway root. That is a PRECONDITION, #
# not a guarantee: it is defeated by `patch.dict(os.environ, ..., clear=True)`, #
# by an explicit `SessionOrchestrator(repo_root=...)`, and by the constructor's #
# own `except Exception: repo_root = ~/GitHub` fallback when get_settings()    #
# raises (server/sessions/orchestrator.py). When it IS defeated the sweep walks #
# the developer's live managed-worktree tree under ~/GitHub with an empty       #
# session registry — every real worktree reads as unowned — and stash-evicts    #
# other sessions' work. That is exactly what #1014 observed in a local `pytest  #
# server/tests/` run:                                                          #
#                                                                              #
#     worktree-janitor: stash failed, discarding path=.../KinDash/2ccac630      #
#                                                                              #
# Guard the two destructive seams rather than the env var: `remove_worktree`   #
# (the only worktree-destroying primitive) and `sweep_orphaned_worktrees` (the  #
# only thing that discovers paths to hand it). Anything outside the system temp #
# dir is refused.                                                              #
#                                                                              #
# Refusing is not enough on its own: `_worktree_janitor_loop` wraps its sweep  #
# in `except Exception: log.exception(...)`, so a guard that only raised would  #
# stop the damage but leave the test green and silent — the original incident's #
# exact shape. Each refusal is therefore also RECORDED, and the autouse         #
# `_no_real_worktree_access` fixture below fails the test on any recording. A   #
# sweep fired from a background task may land after its test finishes, so the   #
# failure can surface on the following test; the recorded path names the root.  #
# --------------------------------------------------------------------------- #
_TMP_ROOT = _run_scratch.SYSTEM_TMP

# Paths a test tried to sweep or destroy outside the temp dir. Appended to from
# janitor threads (`asyncio.to_thread`); list.append is atomic, no lock needed.
_REAL_WORKTREE_VIOLATIONS: list[str] = []


def _is_disposable_path(path) -> bool:
    """True iff *path* lives under the system temp dir — a test's own scratch."""
    try:
        return Path(path).expanduser().resolve().is_relative_to(_TMP_ROOT)
    except (OSError, RuntimeError, TypeError, ValueError):
        return False


def _record_real_worktree_access(what: str, path) -> RuntimeError:
    """Record a refusal and build the error the guarded callable raises."""
    detail = f"{what}({path})"
    _REAL_WORKTREE_VIOLATIONS.append(detail)
    return RuntimeError(
        f"Test attempted {detail} outside the system temp dir {_TMP_ROOT}.\n"
        "This reaches the developer's live managed-worktree tree under "
        "~/GitHub, where the sweep's empty test session registry makes every "
        "REAL session's worktree look unowned and eligible for stash-eviction "
        "(#1014).\n"
        "Point the root at tmp_path (SessionOrchestrator(repo_root=str(tmp_path)) "
        "or the repo-root env var), or patch the callable out."
    )


def _install_real_worktree_guard():
    from viberpit import worktree_transfer, worktrees, worktrees_janitor

    _orig_remove = worktrees.remove_worktree
    if getattr(_orig_remove, "_is_real_worktree_guard", False):
        return  # already guarded (conftest re-imported)

    @functools.wraps(_orig_remove)
    def _guarded_remove_worktree(worktree_path, *args, **kwargs):
        if not _is_disposable_path(worktree_path):
            raise _record_real_worktree_access("remove_worktree", worktree_path)
        return _orig_remove(worktree_path, *args, **kwargs)

    _guarded_remove_worktree._is_real_worktree_guard = True

    _orig_sweep = worktrees_janitor.sweep_orphaned_worktrees

    @functools.wraps(_orig_sweep)
    def _guarded_sweep(repo_root, *args, **kwargs):
        if not _is_disposable_path(repo_root):
            raise _record_real_worktree_access("sweep_orphaned_worktrees", repo_root)
        return _orig_sweep(repo_root, *args, **kwargs)

    _guarded_sweep._is_real_worktree_guard = True
    worktrees_janitor.sweep_orphaned_worktrees = _guarded_sweep

    # Rebind every reference to remove_worktree: the defining module plus the two
    # that captured it at import time via `from ... import remove_worktree`
    # (a later-imported module picks up the guarded attribute itself).
    worktrees.remove_worktree = _guarded_remove_worktree
    for _m in (worktrees_janitor, worktree_transfer):
        if getattr(_m, "remove_worktree", None) is _orig_remove:
            _m.remove_worktree = _guarded_remove_worktree

    # Same shape for the no-repo scratch-dir teardown path (#2123 — same hazard
    # as #1014 above, one seam down: SessionOrchestrator._cleanup_session_paths
    # rmtree's record.cwd whenever it resolves under scratch_base(repo_root),
    # and that root inherits the exact same repo_root fallback hole.
    _orig_remove_scratch = worktrees.remove_scratch_dir

    @functools.wraps(_orig_remove_scratch)
    def _guarded_remove_scratch_dir(scratch_path, *args, **kwargs):
        if not _is_disposable_path(scratch_path):
            raise _record_real_worktree_access("remove_scratch_dir", scratch_path)
        return _orig_remove_scratch(scratch_path, *args, **kwargs)

    _guarded_remove_scratch_dir._is_real_worktree_guard = True
    worktrees.remove_scratch_dir = _guarded_remove_scratch_dir


_install_real_worktree_guard()


def _drain_real_worktree_violations() -> list[str]:
    """Pop and return everything the guard refused since the last drain."""
    drained = list(_REAL_WORKTREE_VIOLATIONS)
    _REAL_WORKTREE_VIOLATIONS.clear()
    return drained


def _fail_on_real_worktree_violations() -> None:
    """Turn any recorded refusal into a test failure. Always drains."""
    leaked = _drain_real_worktree_violations()
    if leaked:
        pytest.fail(
            "Test reached the real worktree tree — refused, but the attempt is a "
            "bug: " + ", ".join(leaked) + "\nSee the #1014 note in "
            "server/tests/conftest.py. If a background janitor loop from an "
            "EARLIER test fired here, fix that test's repo_root.",
            pytrace=False,
        )


@pytest.fixture(autouse=True)
def _no_real_worktree_access():
    """Fail any test whose run reached the real worktree tree (#1014).

    Without this the guard's RuntimeError is swallowed by
    ``_worktree_janitor_loop``'s ``except Exception`` and the test stays green,
    which is how the original leak went unnoticed for a whole test run.
    """
    _drain_real_worktree_violations()
    yield
    _fail_on_real_worktree_violations()


# --------------------------------------------------------------------------- #
# Durable in-memory test DBs — structural fix for the recurring test_ws.py     #
# "no such table: sessions" flake (red CI on PRs #188/#192/#197/#200).         #
#                                                                              #
# ~20 test files point VIBERPIT_DB_URL at `sqlite+aiosqlite:///:memory:`.      #
# SQLAlchemy maps a `:memory:` SQLite URL to a StaticPool, so the ENTIRE DB    #
# lives inside one connection: when that connection closes — engine dispose /  #
# GC on app-lifespan shutdown, or replacement by the next test's init_db() —   #
# the schema is destroyed. A background task that writes AFTER teardown (an    #
# orchestrator status writer persisting `status='ended'`, which is not always  #
# cancelled before the engine goes away) then forces StaticPool to reopen a    #
# FRESH, EMPTY in-memory DB and dies with "no such table: sessions". Whether   #
# the late write lands before or after teardown is a race, so it flaked        #
# intermittently — only in test_ws.py, the one suite that drives the full app  #
# (WebSocket bridge + orchestrator background loops) hard enough to hit it.    #
#                                                                              #
# `server.db._make_engine` is the SOLE engine factory, so wrapping it here     #
# redirects every in-memory URL to a unique temp FILE (durable across          #
# connection close). Each init_db still gets its own empty DB (per-init         #
# isolation); a late write reopens the same file with its tables intact and is  #
# harmless instead of crashing. Production is unaffected (real file DB, never   #
# this shim).                                                                   #
#                                                                              #
# Pool choice — NullPool, NOT StaticPool (issue #890). A StaticPool engine      #
# holds ONE shared DBAPI connection for every operation. Under `-n auto`        #
# contention, when any bounded_wait teardown phase (dispose-db,                 #
# `stop:primary-lease-release`, …) is abandoned mid-query, that single          #
# connection's aiosqlite worker thread is left wedged — and because the engine  #
# keeps a handle to it, `engine.dispose()` / asyncio loop-close must await its  #
# close, hanging TestClient.__exit__'s portal-thread join to the 300s pytest-   #
# timeout (#846/#881/#882). #882 file-backed the DB but kept StaticPool, so the #
# shared wedge-able connection survived and the hang merely migrated phases.    #
# NullPool retains NO connection: it opens a fresh one per operation and closes #
# it on return, so the engine never holds a reusable handle to a checked-out    #
# (possibly wedged) connection — teardown has nothing to await and the flake's  #
# substrate is gone regardless of which phase overruns its budget. The file     #
# backing keeps the schema durable, and WAL keeps COMMITTED writes visible      #
# across the now-separate connections (db_session/get_db always commit).        #
#                                                                               #
# NullPool has no pool to return an ABANDONED checked-out connection to, so it  #
# survives to GC after its loop is gone; the loop-safe worker installed by      #
# server/db/aiosqlite_guard.py is what keeps that harmless (issue #1134).       #
# --------------------------------------------------------------------------- #
def _install_durable_inmemory_db():
    import server.db as _db
    from sqlalchemy.pool import NullPool

    _orig_make_engine = _db._make_engine
    if getattr(_orig_make_engine, "_durable_inmemory_shim", False):
        return  # already wrapped (conftest re-imported)

    def _durable_make_engine(db_url: str, *, poolclass=None):
        if db_url.startswith("sqlite") and ":memory:" in db_url:
            fd, path = tempfile.mkstemp(prefix="viberpit-test-db-", suffix=".sqlite")
            os.close(fd)  # removed with the run root (_run_scratch)
            db_url = f"sqlite+aiosqlite:///{path}"
            # NullPool, not StaticPool: no single shared wedge-able connection,
            # so no abandoned teardown phase can hang loop-close (issue #890).
            poolclass = NullPool
        return _orig_make_engine(db_url, poolclass=poolclass)

    _durable_make_engine._durable_inmemory_shim = True
    _db._make_engine = _durable_make_engine


_install_durable_inmemory_db()


# --------------------------------------------------------------------------- #
# No-real-model guard for the "auto" session-model assessor.                   #
#                                                                              #
# Automation spawns resolve their session model via                            #
# `model_pick.resolve_model`, whose default config value is "auto" — a one-    #
# shot claude-agent-sdk query. Every orchestrator/automation test that walks   #
# a spawn path (pr-doctor fix/consolidate, backlog spawn) would therefore      #
# attempt a REAL model call unless it stubbed the assessor — a silent,         #
# nondeterministic network dependency in ~any spawn test, present or future.   #
#                                                                              #
# `assess_model` is the SOLE entry to the real SDK on this path and already    #
# has a fail-open contract (any failure → None → account default), so the      #
# guard makes "SDK unavailable" the universal test-time truth: calls without   #
# an injected `_query_fn` return None (production's own degraded behavior)     #
# instead of touching the SDK. Direct assessor tests inject `_query_fn` and    #
# exercise the real logic; resolve_model tests inject `_assess`.               #
# --------------------------------------------------------------------------- #
def _install_no_real_model_guard():
    import server.automations.model_pick as _mp

    _orig = _mp.assess_model
    if getattr(_orig, "_no_real_model_guard", False):
        return  # already guarded (conftest re-imported)

    async def _guarded_assess_model(task_summary, *, _query_fn=None, **kw):
        if _query_fn is None:
            return None  # tests never reach the real model; None = fail-open
        return await _orig(task_summary, _query_fn=_query_fn, **kw)

    _guarded_assess_model._no_real_model_guard = True
    _mp.assess_model = _guarded_assess_model


_install_no_real_model_guard()


def _install_no_real_grouping_guard():
    """Same contract as the assess_model guard, for the backlog grouping
    optimizer: ``propose_groups`` is the sole entry to the real SDK on the
    plan-refresh path, and any orchestrator/loop test that walks a refresh
    would otherwise make a REAL Sonnet call. Without an injected ``_query_fn``
    it raises ``GroupingModelError`` — production's own model-failure behavior
    (the refresh seam raises and the loop backs off). Direct grouping tests
    inject ``_query_fn`` and exercise the real logic."""
    import server.automations.backlog_grouping as _bg

    _orig = _bg.propose_groups
    if getattr(_orig, "_no_real_model_guard", False):
        return  # already guarded (conftest re-imported)

    async def _guarded_propose_groups(candidates, config, *, _query_fn=None, **kw):
        if _query_fn is None:
            raise _bg.GroupingModelError(
                "no real grouping model in tests — inject _query_fn")
        return await _orig(candidates, config, _query_fn=_query_fn, **kw)

    _guarded_propose_groups._no_real_model_guard = True
    _bg.propose_groups = _guarded_propose_groups


_install_no_real_grouping_guard()


# --------------------------------------------------------------------------- #
# No-real-SDK-subprocess guard at the SHARED door (issue #1383).               #
#                                                                              #
# The two guards above each close ONE call site. The doors are plural and      #
# growing: nine modules define their own `_default_query_fn` (goal_inference,  #
# title_generator, prompt_refiner, open_question, autopilot_decider,           #
# model_pick, pr_intent, nudge_composer, backlog_grouping) and                 #
# claude_sdk_factory builds three ClaudeSDKClients (session, suggester,        #
# summarizer). Every one of them carries some variant of the comment "lazy —   #
# not available in tests", and every one of them is WRONG: claude-agent-sdk is #
# a hard dependency, so the import succeeds, the SDK falls back to its own     #
# bundled `claude` binary, and the call spends 14-75s discovering it is        #
# `Not logged in`.                                                             #
#                                                                              #
# That is the mechanism behind #1383. A WS test injects a fake only at the     #
# DRIVER door (`SessionOrchestrator(sdk_factory=...)`); the auxiliary paths    #
# the same orchestrator drives — auto-name, suggestions, summaries, goal       #
# inference — reach the SDK by direct module import and escape the fake. On    #
# the 2-vCPU shard several of those serialize inside one test's window, which  #
# is why `test_teardown_unsubscribes_even_with_an_auto_reattach_in_flight`     #
# blew a 120s fence and then a 240s one, seven times, always on shard 2 and    #
# always on a diff disjoint from WS teardown. The fence was never the variable.#
#                                                                              #
# Closing the doors one by one would fix today's flake and leave door #13      #
# open. They all resolve their symbol off the `claude_agent_sdk` PACKAGE at    #
# call time (that is what "lazy" buys), so replacing the two package           #
# attributes here closes every existing and future door with one installer.    #
#                                                                              #
# Shape matters: the stubs fail exactly where the real ones do — `query` on    #
# first iteration, `ClaudeSDKClient` on connect, not construction — so what    #
# runs at each call site is its own existing degrade-on-failure path (return   #
# None / [] and log), the same outcome CI already had, minus the minutes. The  #
# message deliberately avoids every substring `sessions.failure.classify`      #
# treats as transient, so `helper_call` classifies it "other" and does not     #
# burn the retry ladder on it.                                                 #
#                                                                              #
# Opting back in: a test that wants real SDK behaviour replaces the attribute  #
# for its own scope, exactly as test_sdk_factory.py and test_suggestions.py    #
# already do with their own fakes.                                             #
#                                                                              #
# Expect this guard to EXPOSE tests that were green only because of the        #
# latency it removes. It found one:                                            #
# test_ws.py::test_replay_batch_leads_with_reset_on_every_attach drained for a #
# `replayComplete` that, on a now-unloaded event loop, already arrived inside  #
# the first batch frame — the batcher had been flushing mid-replay only        #
# because a stray real spawn kept the loop busy. That is this same bug one     #
# level down, not a defect in the guard; fix such a test, do not re-widen a    #
# fence. `_drain_events`/`_drain_until` are where it will surface, because     #
# their receive_text() has no timeout and so outlives their `timeout` arg.     #
# --------------------------------------------------------------------------- #
_NO_REAL_SDK_MSG = (
    "server tests must not spawn a real SDK subprocess: this call site reached "
    "claude_agent_sdk without an injected fake. Inject one (query_fn=/sdk_factory=/"
    "monkeypatch the attribute) — see server/tests/conftest.py and issue #1383."
)


def _install_no_real_sdk_spawn_guard():
    try:
        import claude_agent_sdk as _sdk
    except ImportError:  # pragma: no cover — nothing to spawn without the SDK
        return
    if getattr(getattr(_sdk, "query", None), "_no_real_sdk_guard", False):
        return  # already guarded (conftest re-imported)

    async def _blocked_query(*args, **kwargs):
        raise RuntimeError(_NO_REAL_SDK_MSG)
        yield  # pragma: no cover — makes this an async GENERATOR, like the real query

    class _BlockedSDKClient:
        """Constructs like the real client; refuses to spawn one."""

        _no_real_sdk_guard = True

        def __init__(self, *args, **kwargs):
            self.options = kwargs.get("options")

        async def connect(self, *args, **kwargs):
            raise RuntimeError(_NO_REAL_SDK_MSG)

        async def __aenter__(self):
            await self.connect()

        async def __aexit__(self, *exc):
            return False

    _blocked_query._no_real_sdk_guard = True
    _sdk.query = _blocked_query
    _sdk.ClaudeSDKClient = _BlockedSDKClient


_install_no_real_sdk_spawn_guard()


# --------------------------------------------------------------------------- #
# Teardown watchdog on every TestClient exit (issue #846).                     #
#                                                                              #
# The dominant CI flake is a random test dying at pytest-timeout's 300s inside #
# TestClient.__exit__ (lifespan shutdown → anyio portal join). faulthandler    #
# shows only thread stacks — the portal loop "idle in select" — because the    #
# never-completing thing is a coroutine. Wrapping __exit__ HERE covers every   #
# TestClient in the suite with one installer: grab the app loop through the    #
# portal while it is still healthy, arm a threading.Timer, and if teardown     #
# overruns ~45s dump every asyncio task (name + coroutine await-chain frames)  #
# to the real stderr so the hang names its culprit. Happy path: timer          #
# cancelled, zero overhead. Tune via VIBERPIT_TEARDOWN_WATCHDOG_S.             #
# --------------------------------------------------------------------------- #
def _install_testclient_teardown_watchdog():
    import asyncio as _asyncio

    from fastapi.testclient import TestClient as _TestClient

    from server.tests.teardown_watchdog import TeardownWatchdog

    _orig_exit = _TestClient.__exit__
    if getattr(_orig_exit, "_teardown_watchdog_shim", False):
        return  # already wrapped (conftest re-imported)

    def _watched_exit(self, *exc):
        loop = None
        portal = getattr(self, "portal", None)
        if portal is not None:
            try:
                loop = portal.call(_asyncio.get_running_loop)
            except Exception:
                loop = None
        if loop is None:  # client never entered / portal gone — nothing to watch
            return _orig_exit(self, *exc)
        with TeardownWatchdog(loop, label="TestClient.__exit__"):
            return _orig_exit(self, *exc)

    _watched_exit._teardown_watchdog_shim = True
    _TestClient.__exit__ = _watched_exit


_install_testclient_teardown_watchdog()


# --------------------------------------------------------------------------- #
# mTLS cert fixture for testing mutual TLS scenarios                         #
# --------------------------------------------------------------------------- #
import dataclasses

import pytest

from server.tests.tls_certs import make_ca, make_leaf, write_pem_cert, write_pem_key


@dataclasses.dataclass(frozen=True)
class MTLSCerts:
    ca: str
    server_cert: str
    server_key: str
    client_cert: str
    client_key: str
    client_other_cert: str
    client_other_key: str
    rogue_ca: str
    rogue_client_cert: str
    rogue_client_key: str


@pytest.fixture
def mtls_certs(tmp_path) -> MTLSCerts:
    d = tmp_path / "tls"
    d.mkdir()
    ca_key, ca_cert = make_ca()
    write_pem_cert(d / "ca.pem", ca_cert)
    s_key, s_cert = make_leaf(ca_key, ca_cert, "sessiond",
                              san_dns=["localhost"], san_ip=["127.0.0.1"])
    write_pem_cert(d / "server.pem", s_cert)
    write_pem_key(d / "server.key", s_key)
    c_key, c_cert = make_leaf(ca_key, ca_cert, "edge")
    write_pem_cert(d / "client.pem", c_cert)
    write_pem_key(d / "client.key", c_key)
    co_key, co_cert = make_leaf(ca_key, ca_cert, "edge-other")   # SAME CA, different identity
    write_pem_cert(d / "client_other.pem", co_cert)
    write_pem_key(d / "client_other.key", co_key)
    rca_key, rca_cert = make_ca()
    write_pem_cert(d / "rogue_ca.pem", rca_cert)
    rc_key, rc_cert = make_leaf(rca_key, rca_cert, "rogue")
    write_pem_cert(d / "rogue_client.pem", rc_cert)
    write_pem_key(d / "rogue_client.key", rc_key)
    return MTLSCerts(
        ca=str(d / "ca.pem"),
        server_cert=str(d / "server.pem"), server_key=str(d / "server.key"),
        client_cert=str(d / "client.pem"), client_key=str(d / "client.key"),
        client_other_cert=str(d / "client_other.pem"),
        client_other_key=str(d / "client_other.key"),
        rogue_ca=str(d / "rogue_ca.pem"),
        rogue_client_cert=str(d / "rogue_client.pem"),
        rogue_client_key=str(d / "rogue_client.key"),
    )


# --------------------------------------------------------------------------- #
# Postgres-backed test harness (Task 1: server/postgres-migration)
# --------------------------------------------------------------------------- #
import pytest_asyncio


@pytest.fixture(scope="session")
def pg_url() -> str:
    """VIBERPIT_TEST_PG_URL, guarded against ever pointing at production.

    pg_engine (below) unconditionally drop_all's this database. A cutover
    operator's shell can plausibly hold BOTH the production $PG_URL and
    VIBERPIT_TEST_PG_URL at once (see docs/runbooks/postgres-cutover.md) — one
    wrong export and a stray test run would drop the production schema. This
    contradicts the "Production isolation" guarantee at the top of this file,
    so it is enforced the same way: fail fast, before any connection is made,
    rather than trust the caller got the env right.

    The only check that's actually safe here is a naming convention — refuse
    to proceed unless the *database name* in the URL contains "test". This
    does not require the database to exist or be reachable.
    """
    url = os.environ.get("VIBERPIT_TEST_PG_URL")
    if not url:
        pytest.skip("VIBERPIT_TEST_PG_URL not set")
    from urllib.parse import urlsplit
    db_name = urlsplit(url).path.lstrip("/")
    if "test" not in db_name.lower():
        pytest.fail(
            f"VIBERPIT_TEST_PG_URL targets database {db_name!r}, which does not "
            f"contain 'test'. Refusing to run: pg_engine unconditionally "
            f"drop_all's this database, and this fixture must never be pointed "
            f"at a production database. Point VIBERPIT_TEST_PG_URL at a "
            f"database whose name contains 'test' (e.g. 'ccswitch_test').")
    return url


@pytest_asyncio.fixture(scope="session", loop_scope="session")
async def pg_engine(pg_url):
    """A Postgres engine with the full schema, torn down after the session.

    Session-scoped because create_all/drop_all over 26 tables is far too slow to
    repeat per test. Tests that need isolation must clean up their own rows.

    Session-scoped + loop_scope="session": any test consuming this fixture MUST
    carry @pytest.mark.asyncio(loop_scope="session") on its own marker, or you'll
    hit a confusing "Future attached to a different loop" error that looks like a
    database problem but isn't (pytest-asyncio 1.4.0 strict mode).
    """
    from sqlalchemy.ext.asyncio import create_async_engine
    from server.db.models import Base

    engine = create_async_engine(pg_url)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
        await conn.run_sync(Base.metadata.create_all)
    try:
        yield engine
    finally:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.drop_all)
        await engine.dispose()
