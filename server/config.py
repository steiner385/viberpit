"""ViberPit web backend configuration.

Reads settings from environment variables. For a dev run, copy .env.example → .env and
fill in values; a systemd-managed process ignores .env (see ``_dotenv_file``).
"""
import os
from collections.abc import Callable
from pathlib import Path
from typing import Any, TypeVar

from viberpit import brand
from viberpit.env_compat import mirror_legacy_env
from server.obs.logdir import default_log_dir

_T = TypeVar("_T")

# Every alias below spells the legacy prefix, and this module reads os.environ in its
# body. Mirror before any of that, so a host whose env file has already moved to
# VIBERPIT_* still configures the process. Idempotent: a no-op after the entrypoint's
# call (server/__init__.py for the server, main() for the CLIs).
mirror_legacy_env()


def env_float(name: str, default: float, *, minimum: float | None = None) -> float:
    """Parse a float tuning knob from the environment, tolerating a bad value.

    THE single parser for float env knobs — every caller routes through here so the
    fallback/clamp rules cannot drift between modules (constitution VI).

    A typo'd override must not crash daemon startup, and a syntactically valid but
    nonsensical one must not be honoured: a non-numeric, NaN/inf, or below-``minimum``
    value falls back to *default*. That clamp is load-bearing for timeouts —
    ``VIBERPIT_TRANSCRIPT_WINDOW_CEILING_S=0`` would otherwise make the ceiling fire
    instantly and turn every transcript into an empty one.
    """
    raw = os.environ.get(name)
    if raw is None:
        return default
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return default
    if value != value or value in (float("inf"), float("-inf")):  # NaN / ±inf
        return default
    if minimum is not None and value < minimum:
        return default
    return value


def opt_csv_items(raw: str | None) -> list[str] | None:
    """Parse an OPTIONAL comma-separated env knob into a list.

    THE single parser for the reauth "unset → core default, set-but-empty → none"
    knobs, so the tri-state cannot drift between the pydantic Settings and the
    dataclass fallback (constitution VI). ``None`` in → ``None`` out (use the
    library default); ``""`` in → ``[]`` out (explicitly disabled).
    """
    if raw is None:
        return None
    return [item.strip() for item in raw.split(",") if item.strip()]



def set_but_empty(name: str, fallback: Callable[[], _T]) -> Callable[[], str | _T]:
    """A pydantic ``default_factory`` for a field whose SET-BUT-EMPTY value means
    something ("carry none", "no file log", "no gated tier").

    ``Settings`` ignores empty env values (``env_ignore_empty``, #3386): pydantic then
    calls the default factory, and this one still returns ``""`` when *name* is set
    to the empty string, else ``fallback()``. A non-empty value never reaches it.

    The four users are ``VIBERPIT_REAUTH_EXTENSIONS``, ``VIBERPIT_REAUTH_COOKIE_HOSTS``,
    ``VIBERPIT_LOG_DIR`` and ``VIBERPIT_MODEL_APPROVAL_DENYLIST``.

    Two known edges of ``env_ignore_empty``:

    * Inside a session, a name the daemon had set reaches the session's processes as
      ``""`` (``env_compat.withheld_env``). For these four that reads as "set but
      empty" — carry no extension or cookie, log to stdout only, gate no model tier —
      not as the daemon's value or the default. Only a ViberPit process run by hand in
      a session sees it; the edge and daemon refuse to start on a blanked env
      (``startup_guard``), and the CLI reads none of the four.
    * Dev runs only: outside systemd, Settings also reads a ``.env`` in the working
      directory (``_dotenv_file``). An empty value in the shell used to override that
      file; now it is ignored and the ``.env`` value applies. A systemd-managed process
      never reads ``.env``, so production is unaffected."""
    def factory() -> str | _T:
        return "" if os.environ.get(name) == "" else fallback()
    return factory


def parse_public_origin(raw: str | None) -> str | None:
    """THE single validator for ``VIBERPIT_PUBLIC_ORIGIN`` (MCP auth overhaul phase 4), shared
    by both Settings classes. Unset or blank is ``None`` (one-tap sign-in off). Otherwise the
    value must be ``https://host[:port]``: a bare trailing ``/`` is dropped, and a path,
    query, fragment, userinfo, bad port or any non-https scheme raises ``ValueError``; the
    settings layer (:func:`public_origin_or_none`) degrades that to unset with one ERROR.
    The host is lower-cased."""
    import urllib.parse

    value = (raw or "").strip()
    if not value:
        return None
    err = ValueError("VIBERPIT_PUBLIC_ORIGIN must be https://host[:port] with no path")
    if any(c.isspace() for c in value):
        raise err
    parts = urllib.parse.urlsplit(value)
    try:
        port = parts.port
    except ValueError:
        raise err from None
    if (parts.scheme != "https" or not parts.hostname or parts.username is not None
            or parts.password is not None or parts.path not in ("", "/") or parts.query
            or parts.fragment or "?" in value or "#" in value or port == 0):
        raise err
    host = parts.hostname.lower()
    if ":" in host:          # IPv6 literal
        host = f"[{host}]"
    return f"https://{host}" + (f":{port}" if port is not None else "")


_public_origin_errors_logged: set[str] = set()


def public_origin_or_none(raw: str | None) -> str | None:
    """The settings layer's fail-soft read of ``VIBERPIT_PUBLIC_ORIGIN``. The session
    daemon shares the edge's env file and builds Settings too, so a typo must never crash
    it: an invalid value is treated as unset (one-tap off, paste-back everywhere) and logs
    one ERROR per process per value, not one per ``get_settings()`` call."""
    try:
        return parse_public_origin(raw)
    except ValueError as exc:
        value = (raw or "").strip()
        if value not in _public_origin_errors_logged:
            _public_origin_errors_logged.add(value)
            import logging

            logging.getLogger("server.config").error(
                "%s; got %r. One-tap MCP sign-in is disabled (paste-back only)",
                exc, value)
        return None


def _rules_trust_local_host_from_process_env() -> bool:
    """THE single reader of ``VIBERPIT_RULES_TRUST_LOCAL_HOST`` (spec 2026-10-14).

    Reads the process environment only, never ``.env``: the pydantic ``env_file`` is
    resolved against the edge's working directory (the deploy checkout), which the
    operator's user, and so every agent session, can write. This flag switches off an
    agent-facing security gate, so it must come from the root-owned EnvironmentFile
    that systemd applies at start, which nothing can change while the process runs.
    Both Settings classes expose it through a read-only property over this helper.
    The legacy prefix is covered by ``mirror_legacy_env()``, which both
    ``get_settings()`` branches run before constructing Settings.
    """
    raw = os.environ.get("VIBERPIT_RULES_TRUST_LOCAL_HOST", "false")
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _dotenv_file() -> str | None:
    """The ``.env`` Settings reads, or None under systemd (#3073).

    ``get_settings()`` builds a fresh Settings per call, and pydantic resolves
    ``env_file`` against the working directory, which for the deployed edge and
    daemon is the deploy checkout: writable by the operator's user, so by every
    agent session. Read live, that file would let a session change security
    settings (VIBERPIT_EXPOSURE, the allowlist, …) on the running
    edge. systemd sets ``INVOCATION_ID`` for every unit it starts, so a managed
    process takes its config from the root-owned EnvironmentFile alone; dev runs
    from a shell keep the ``.env`` convenience.
    """
    return None if os.environ.get("INVOCATION_ID") else ".env"


def _reauth_chrome_profile_default() -> Path:
    """Dedicated reauth Chrome profile path, via the core's single definition."""
    from viberpit.paths import reauth_chrome_profile_dir

    return reauth_chrome_profile_dir()


try:
    from pydantic_settings import BaseSettings
    from pydantic import Field, field_validator

    class Settings(BaseSettings):
        """Application settings loaded from environment variables."""

        def __init__(self, **kwargs: Any) -> None:
            # Fill either prefix from the other before pydantic reads the aliases.
            mirror_legacy_env()
            kwargs.setdefault("_env_file", _dotenv_file())
            super().__init__(**kwargs)

        host: str = Field(default="127.0.0.1", alias="VIBERPIT_HOST")
        port: int = Field(default=8787, alias="VIBERPIT_PORT")
        db_url: str = Field(
            default_factory=lambda: (
                f"sqlite+aiosqlite:///{Path.home() / '.claude-accounts' / 'ccswitch.db'}"
            ),
            alias="VIBERPIT_DB_URL",
        )
        master_key: str | None = Field(default=None, alias="VIBERPIT_MASTER_KEY")
        session_secret: str | None = Field(default=None, alias="VIBERPIT_SESSION_SECRET")
        tailnet_allowlist: str = Field(default="", alias="VIBERPIT_TAILNET_ALLOWLIST")
        # Peers entitled to ASSERT an identity via the Tailscale-User-Login header.
        # Loopback is always trusted (the `tailscale serve` proxy reaches the edge
        # there); this adds addresses for any other front-end that stamps the header,
        # e.g. a container gateway. Empty = loopback only.
        trusted_proxy_ips: str = Field(default="", alias="VIBERPIT_TRUSTED_PROXY_IPS")
        # Exposure tier (#1410, server/auth/exposure.py): loopback | tailnet | lan |
        # public. Validated fail-closed at edge startup; each tier names what it
        # requires. A device without Tailscale signs in with a passkey — there is no
        # anonymous path in any tier (constitution IV).
        exposure: str = Field(default="tailnet", alias="VIBERPIT_EXPOSURE")
        # App-level strong authentication (passkeys / WebAuthn, server/auth/webauthn.py).
        # Off = no /api/auth/webauthn/* or /api/auth/credentials* route exists. Required
        # in the lan and public tiers.
        webauthn_enabled: bool = Field(default=False, alias="VIBERPIT_WEBAUTHN_ENABLED")
        # Idle timeout for a passkey session: untouched this long, the cookie stops
        # authenticating (the 24 h absolute expiry still applies).
        session_idle_s: int = Field(default=28800, alias="VIBERPIT_SESSION_IDLE_S")
        github_app_id: int | None = Field(default=None, alias="VIBERPIT_GITHUB_APP_ID")
        github_app_installation_id: int | None = Field(
            default=None, alias="VIBERPIT_GITHUB_APP_INSTALLATION_ID")
        github_app_private_key_path: str | None = Field(
            default=None, alias="VIBERPIT_GITHUB_APP_PRIVATE_KEY_PATH")
        repo_root: str = Field(
            default_factory=lambda: str(Path.home() / "GitHub"),
            alias="VIBERPIT_REPO_ROOT",
        )
        # Empty = discover the live desktop (server/sessions/desktop_session.py); explicit ":N" still wins.
        reauth_display: str = Field(default="", alias="VIBERPIT_REAUTH_DISPLAY")
        # Source profile the reauth flow copies from. Defaults to a dedicated,
        # ViberPit-owned profile — pointing this at the operator's everyday
        # ~/.config/google-chrome/Default is opt-in, because everything under it is
        # one missed cleanup away from sitting in reauth-tmp (#1105).
        chrome_profile: str = Field(
            default_factory=lambda: str(_reauth_chrome_profile_default()),
            alias="VIBERPIT_CHROME_PROFILE",
        )
        # Extension ids carried into the temp login profile (comma list). Unset → the
        # core default (1Password, viberpit.auth_login.REAUTH_EXTENSION_IDS); set but
        # empty → carry none. Spec: 2026-09-04-reauth-profile-fidelity-design.md D2.
        reauth_extension_ids: str | None = Field(
            default_factory=set_but_empty("VIBERPIT_REAUTH_EXTENSIONS", lambda: None),
            alias="VIBERPIT_REAUTH_EXTENSIONS")
        # Domains whose cookies are carried into the temp login profile (comma list).
        # Unset → the core default (viberpit.auth_login.REAUTH_COOKIE_HOSTS, empty);
        # set but empty → carry none. Setting e.g. "google.com" re-presents that
        # session from a throwaway profile — see the warning on REAUTH_COOKIE_HOSTS.
        reauth_cookie_hosts: str | None = Field(
            default_factory=set_but_empty("VIBERPIT_REAUTH_COOKIE_HOSTS", lambda: None),
            alias="VIBERPIT_REAUTH_COOKIE_HOSTS")
        # Copy the source profile's saved-password database into the temp profile.
        # An OAuth login never needs it; off by default (#1105).
        reauth_copy_login_data: bool = Field(
            default=False, alias="VIBERPIT_REAUTH_COPY_LOGIN_DATA")
        # A human doing a fresh Google login on a cold browser can take several
        # minutes; the timeout must outlast that or it tears down the localhost
        # callback listener mid-login (zombie consent page).
        reauth_timeout_s: float = Field(default=900.0, alias="VIBERPIT_REAUTH_TIMEOUT_S")
        enable_xvfb: bool = Field(default=False, alias="VIBERPIT_ENABLE_XVFB")
        # Route a session's GUI to the host's real X display when the requesting
        # client sits on that host (tailscale whois node == self_host_name()).
        # Gated at spawn time on the X socket actually existing, so a headless
        # worker never sees a native session. Design:
        # docs/superpowers/specs/2026-09-06-native-display-routing-design.md
        native_display_enabled: bool = Field(default=True, alias="VIBERPIT_NATIVE_DISPLAY_ENABLED")
        # Empty = discover the live desktop (server/sessions/desktop_session.py).
        native_display: str = Field(default="", alias="VIBERPIT_NATIVE_DISPLAY")
        # auto|wayland|x11 — auto = Wayland-native browsers on a Wayland desktop.
        native_browser_platform: str = Field(default="auto", alias="VIBERPIT_NATIVE_BROWSER_PLATFORM")
        enable_adoption: bool = Field(default=False, alias="VIBERPIT_ENABLE_ADOPTION")
        display_start: int = Field(default=100, alias="VIBERPIT_DISPLAY_START")
        display_count: int = Field(default=12, alias="VIBERPIT_DISPLAY_COUNT")
        max_browsers: int = Field(default=6, alias="VIBERPIT_MAX_BROWSERS")
        xvfb_resolution: str = Field(default="1280x800x24", alias="VIBERPIT_XVFB_RESOLUTION")
        # Pass --no-sandbox to the managed Chromium. A conscious security downgrade for
        # hosts where kernel.apparmor_restrict_unprivileged_userns=1 would otherwise FATAL
        # it at startup (quickstart §8b); keep OFF unless the host requires it (issue #136).
        chromium_no_sandbox: bool = Field(default=False, alias="VIBERPIT_CHROMIUM_NO_SANDBOX")
        # Grace window (s) after spawning a managed browser before reporting success, so a
        # startup-FATAL launch isn't counted as live. 0 disables the check.
        browser_liveness_s: float = Field(default=0.3, alias="VIBERPIT_BROWSER_LIVENESS_S")
        # Budget (s) for a fresh Xvfb to accept the cookie handshake; polling returns at once when ready.
        x11_ready_timeout_s: float = Field(default=10.0, alias="VIBERPIT_X11_READY_TIMEOUT_S")
        enable_copilot: bool = Field(default=False, alias="VIBERPIT_ENABLE_COPILOT")
        # Claude in Chrome for eligible sessions (server/browsers/policy.py). Off = no `--chrome`.
        claude_in_chrome_enabled: bool = Field(default=False, alias="VIBERPIT_ENABLE_CLAUDE_IN_CHROME")
        copilot_port_base: int = Field(default=4142, alias="VIBERPIT_COPILOT_PORT_BASE")
        copilot_port_count: int = Field(default=8, alias="VIBERPIT_COPILOT_PORT_COUNT")
        copilot_idle_grace_s: float = Field(default=300.0, alias="VIBERPIT_COPILOT_IDLE_GRACE_S")
        # Host platforms this runner can run work for, beyond linux ("windows" = a VM
        # reachable at `windows_vm_ssh_host`). Advertised on the daemon's /info.
        host_platforms: str = Field(default="", alias="VIBERPIT_HOST_PLATFORMS")
        # Per-host display target bridge (spec 2026-11-25-per-host-display-target). Kill
        # switch: false => every host behaves as local. accept_from = comma-separated source
        # host names allowed to bridge onto THIS host's desktop.
        display_bridge_enabled: bool = Field(default=True, alias="VIBERPIT_DISPLAY_BRIDGE_ENABLED")
        display_bridge_accept_from: str = Field(default="", alias="VIBERPIT_DISPLAY_BRIDGE_ACCEPT_FROM")
        display_bridge_x11: bool = Field(default=True, alias="VIBERPIT_DISPLAY_BRIDGE_X11")
        display_bridge_start_timeout_s: float = Field(
            default=15.0, alias="VIBERPIT_DISPLAY_BRIDGE_START_TIMEOUT_S")
        display_bridge_grace_s: float = Field(default=60.0, alias="VIBERPIT_DISPLAY_BRIDGE_GRACE_S")
        windows_vm_ssh_host: str = Field(default="win11", alias="VIBERPIT_WINDOWS_VM_SSH_HOST")
        # Path of the guide appended to a `windows` session's instructions
        # (server/sessions/platform_guide.py). Unset = no guide.
        host_platform_guide_windows: str | None = Field(
            default=None, alias="VIBERPIT_HOST_PLATFORM_GUIDE_WINDOWS")
        # Native OpenAI Codex (server/codex). Both flags default FALSE — this is a
        # launch flag, and absence or incompatibility must disable Codex ONLY. The
        # external-token API is the experimental app-server surface runners use to
        # authenticate without holding a credential, so it is gated separately.
        codex_enabled: bool = Field(default=False, alias="VIBERPIT_CODEX_ENABLED")
        codex_external_auth_enabled: bool = Field(
            default=False, alias="VIBERPIT_CODEX_EXTERNAL_AUTH_ENABLED")
        # Automation parity (Phase 7). Separate from `codex_enabled` because an
        # INTERACTIVE Codex session has a human watching it, while an automation
        # session runs unattended in full-auto with git/gh/pytest — so enabling
        # Codex for humans must not enable it for control loops. Turning this off
        # forces every `codex_allowed` origin back to Claude without an operator
        # having to unwind each origin's config (server/automations/engine_policy.py).
        codex_automations_enabled: bool = Field(
            default=False, alias="VIBERPIT_CODEX_AUTOMATIONS_ENABLED")
        codex_bin: str = Field(default="codex", alias="VIBERPIT_CODEX_BIN")
        # Comma list of `codex --version` strings an operator has verified beyond
        # the pin in server/codex/schema.py. It WIDENS the pinned set; it can never
        # remove the version this code was written against.
        codex_supported_versions: str = Field(
            default="", alias="VIBERPIT_CODEX_SUPPORTED_VERSIONS")
        codex_idle_grace_s: float = Field(default=300.0, alias="VIBERPIT_CODEX_IDLE_GRACE_S")
        # How long the edge's authorization projection stays valid at the credential
        # authority, and how often the edge renews it. The authority stops issuing
        # when the lease lapses, so `interval < lease` is not a tuning preference —
        # a single missed renewal must not take Codex down.
        codex_auth_sync_lease_s: float = Field(
            default=900.0, alias="VIBERPIT_CODEX_AUTH_SYNC_LEASE_S")
        codex_auth_sync_interval_s: float = Field(
            default=300.0, alias="VIBERPIT_CODEX_AUTH_SYNC_INTERVAL_S")
        # Cache lifetimes for the per-account Codex `model/list` and
        # `account/rateLimits/read` answers. Both are cheap to re-fetch and both are
        # per (account, CLI version), so these are short.
        codex_model_cache_s: float = Field(
            default=300.0, alias="VIBERPIT_CODEX_MODEL_CACHE_S")
        codex_quota_cache_s: float = Field(
            default=60.0, alias="VIBERPIT_CODEX_QUOTA_CACHE_S")
        # Android app signing-cert SHA-256 fingerprints (comma list) published in
        # /.well-known/assetlinks.json. Unset → the release default
        # (server/api/well_known.py); set but empty → publish none.
        android_cert_sha256: str | None = Field(
            default=None, alias="VIBERPIT_ANDROID_CERT_SHA256")
        # Server-side dictation (server/stt): off by default; needs the `stt` extra.
        enable_stt: bool = Field(default=False, alias="VIBERPIT_ENABLE_STT")
        stt_model: str = Field(default="base.en", alias="VIBERPIT_STT_MODEL")
        stt_cpu_threads: int = Field(default=4, alias="VIBERPIT_STT_CPU_THREADS")
        stt_tick_s: float = Field(default=1.0, alias="VIBERPIT_STT_TICK_S")
        stt_max_concurrent: int = Field(default=3, alias="VIBERPIT_STT_MAX_CONCURRENT")
        stt_max_session_s: float = Field(default=600.0, alias="VIBERPIT_STT_MAX_SESSION_S")
        log_level: str = Field(default="INFO", alias="VIBERPIT_LOG_LEVEL")
        # Per-HOST by construction — see server/obs/logdir.py. The old default asked
        # `os.access("/var/log", os.W_OK)` (the parent, root-owned, so always false
        # under User=tony) and fell through to the sshfs-shared account store, where
        # two hosts rotated one file (#1010).
        # Set but empty = stdout only. pydantic-settings reads the alias itself and
        # calls default_factory when the var is absent or empty (env_ignore_empty);
        # set_but_empty keeps the empty meaning. The dataclass fallback below has no
        # alias machinery and reads the env itself.
        log_dir: str = Field(default_factory=set_but_empty("VIBERPIT_LOG_DIR", default_log_dir),
                             alias="VIBERPIT_LOG_DIR")
        client_log_level: str = Field(default="warn", alias="VIBERPIT_CLIENT_LOG_LEVEL")
        # Field Core Web Vitals (#1411). On by default: the targets in the issue are
        # stated as field p75s, and a collector nobody remembers to switch on measures
        # nothing. The kill switch is here for the case where the ingest itself is the
        # problem — it stops the browser collecting AND the endpoint accepting.
        web_vitals_enabled: bool = Field(default=True, alias="VIBERPIT_WEB_VITALS_ENABLED")
        # How long a raw sample is kept. p75s are read over hours or days, never
        # months, and this table takes ~5 rows per page load, so the retention window
        # is what keeps it bounded (pruned opportunistically on ingest).
        web_vitals_retention_days: int = Field(
            default=30, alias="VIBERPIT_WEB_VITALS_RETENTION_DAYS")
        # Override the directory used for archived session working directories.
        # Defaults to $VIBERPIT_HOME/archive. Set to a path on a larger/slower
        # drive to keep live session data and archives on separate filesystems.
        archive_home: str | None = Field(default=None, alias="VIBERPIT_ARCHIVE_HOME")
        # Comma-separated name=endpoint pairs seeded into the host registry on startup
        # (insert-if-absent by name; existing rows are never overwritten, so operator
        # changes via the Fleet UI survive restarts).
        #
        # Deployed topology: rocky is the SOLE targeted session runner. dobby is the
        # edge/master (web UI, config, reauth, deploy) and its local ccswitch-daemon is
        # deliberately disabled after the rocky session-host cutover. A deploy now fans
        # out to every row here (server/deploy/runners.py), reaching each host over its
        # registered ``ssh_host``. Production therefore sets this to rocky ONLY, in
        # the out-of-band /etc/ccswitch/ccswitch.env:
        #   VIBERPIT_FLEET_HOSTS=rocky=https://rocky.tail0dd570.ts.net:9443
        # Adding dobby (…,dobby=https://dobby:9443) is a supported but currently-unenabled
        # two-host expansion (fleet plan Task 13); the ranking/routing code is already
        # N-host, so this is a config flip, not a code change.
        fleet_hosts: str = Field(default="", alias="VIBERPIT_FLEET_HOSTS")
        # Model-approval gate. Which model TIERS require human approval (comma list,
        # matched via model_catalog.model_tier), and the action a gated tier triggers.
        # Overridable per-install by AppSettings and per-account by the ledger; this is
        # the ops-level default (see server/sessions/model_policy.resolve_model_policy).
        model_approval_action: str = Field(
            default="require_approval", alias="VIBERPIT_MODEL_APPROVAL_ACTION")
        model_approval_denylist: str = Field(  # set but empty = no gated tier
            default_factory=set_but_empty("VIBERPIT_MODEL_APPROVAL_DENYLIST", lambda: "fable"),
            alias="VIBERPIT_MODEL_APPROVAL_DENYLIST")
        # Self-directed model switching: whether sessions are told they may request a
        # model change (and whether a marker found in output is acted on at all).
        self_model_switch_enabled: bool = Field(
            default=True, alias="VIBERPIT_SELF_MODEL_SWITCH_ENABLED")
        # How many model switches one session may auto-apply before further requests
        # are parked for a human instead. Bounds a session driving itself in circles.
        self_model_switch_cap: int = Field(
            default=3, alias="VIBERPIT_SELF_MODEL_SWITCH_CAP")
        # Roadmap auto-execution (spec 2026-09-14 D9): process-wide kill switch. Off
        # forces every product's risk tolerance to `cautious` without touching any policy.
        # New settings take the VIBERPIT_ prefix (#1591); mirror_legacy_env() fills it from
        # VIBERPIT_ on hosts still on the old one.
        gate_autoresolve_enabled: bool = Field(
            default=True, alias="VIBERPIT_GATE_AUTORESOLVE_ENABLED")
        # Capacity Governor (spec 2026-09-19 §6, D10): process-wide kill switch for
        # `act` mode. Off holds every governor row to monitor-only, regardless of
        # its configured mode — phase 1's `act` writes `applied: false` and phase
        # 2's runner refuses to read a plan the switch has disowned.
        capacity_governor_enabled: bool = Field(
            default=True, alias="VIBERPIT_CAPACITY_GOVERNOR_ENABLED")
        # Automation dispatch balance (2026-09-20): the primary daemon's own
        # automation loops (Backlog Runner, PR Doctor, ...) call their co-located
        # edge's internal API instead of spawning unconditionally on the primary's
        # own host, so an automation-originated session gets the same capacity
        # ranking (server/sessions/fleet.py:rank_hosts) a human/API dispatch gets.
        # Off = the pre-existing direct local create (server/sessions/
        # internal_dispatch.py falls back to it on any transport failure anyway).
        automation_host_routing_enabled: bool = Field(
            default=True, alias="VIBERPIT_AUTOMATION_HOST_ROUTING_ENABLED")
        # Per-session in-process MCP surface for coding sessions (session tools spec §3).
        # Off = no in-process server is mounted and no instruction is appended.
        session_tools_enabled: bool = Field(
            default=True, alias="VIBERPIT_SESSION_TOOLS_ENABLED")
        # Standing "always allow" permission rules (spec 2026-10-11). Off = no rule is
        # consulted or suggested; every prompt cards as before.
        permission_rules_enabled: bool = Field(
            default=True, alias="VIBERPIT_PERMISSION_RULES_ENABLED")
        # rules_trust_local_host is a property below, NOT a Field: a Field would also be
        # read from the user-writable .env (see _rules_trust_local_host_from_process_env).
        # MCP live status (spec 2026-10-09): driver polling, persistence, probe, readout.
        mcp_status_enabled: bool = Field(default=True, alias="VIBERPIT_MCP_STATUS_ENABLED")
        # Per-repo MCP server scope + live session toggles (spec 2026-10-09 repo-scope).
        mcp_scope_enabled: bool = Field(default=True, alias="VIBERPIT_MCP_SCOPE_ENABLED")
        # D-18 dev-server detection (``server/sessions/dev_servers.py``), read on the daemon
        # that owns the session. Off = every session lists no dev servers, so none opens.
        dev_server_detect_enabled: bool = Field(
            default=True, alias="VIBERPIT_DEV_SERVER_DETECT_ENABLED")
        # D-18 dev servers published by Docker (#3350): list ports of running compose
        # containers whose working dir is in a session's worktree, read from the Docker
        # Engine API socket. Opt-in: reading that socket needs root-equivalent access.
        dev_server_docker_enabled: bool = Field(
            default=False, alias="VIBERPIT_DEV_SERVER_DOCKER_ENABLED")
        dev_server_docker_socket: str = Field(
            default="/var/run/docker.sock", alias="VIBERPIT_DEV_SERVER_DOCKER_SOCKET")
        # Plugin marketplace install/update/add (D-16c). Off = those routes 404
        # ``plugin_install_disabled`` and browse is empty; enable/disable, uninstall and
        # marketplace remove stay available.
        plugin_install_enabled: bool = Field(
            default=True, alias="VIBERPIT_PLUGIN_INSTALL_ENABLED")
        # The single MCP OAuth refresher (spec 2026-10-13). Off = no MCP grant is refreshed
        # and a token expires until the next login. Runs only on the refresh authority.
        mcp_oauth_refresh_enabled: bool = Field(
            default=True, alias="VIBERPIT_MCP_OAUTH_REFRESH_ENABLED")
        # The edge's own https origin for MCP OAuth callbacks (phase 4 one-tap sign-in).
        # Unset = one-tap off, every server signs in by paste-back. Never derived from
        # request headers. Invalid = unset + one ERROR (public_origin_or_none).
        public_origin: str | None = Field(default=None, alias="VIBERPIT_PUBLIC_ORIGIN")
        # Extra browser origins admitted by the Origin allowlist (server/auth/origin.py),
        # comma-separated ``scheme://host[:port]``. The public origin, same-origin requests
        # to a configured or loopback hostname, and (VIBERPIT_DEV=1) Vite are always in.
        allowed_origins: str = Field(default="", alias="VIBERPIT_ALLOWED_ORIGINS")

        @field_validator("public_origin", mode="before")
        @classmethod
        def _validate_public_origin(cls, v: Any) -> str | None:
            return public_origin_or_none(v)
        # How many report_feedback rows one session may file (spec §4). Further reports
        # are recorded as "capped": visible, never filed.
        session_feedback_cap: int = Field(
            default=3, alias="VIBERPIT_SESSION_FEEDBACK_CAP")
        # Child sessions (spec 2026-09-11-child-session-dispatch §4.7): a Claude session
        # may spawn linked child sessions through the `dispatch_session` tool. Off = the
        # tool is not mounted and the orchestrator refuses a dispatch.
        child_sessions_enabled: bool = Field(
            default=True, alias="VIBERPIT_CHILD_SESSIONS_ENABLED")
        # Fork from here (D-8) kill switch: off = no engine advertises the ``fork``
        # capability and POST /api/sessions/{id}/fork answers 409 FORK_UNAVAILABLE.
        # Gates a hidden CLI flag (--resume-session-at), per constitution I.
        fork_enabled: bool = Field(default=True, alias="VIBERPIT_FORK_ENABLED")
        # Rewind to here (D-9) kill switch: off = no engine advertises ``rewind``, and
        # spawns stop enabling file checkpointing and the prompt echo. Gates internal
        # CLI control requests (rewind_files dry runs, rewind_conversation), per
        # constitution I.
        rewind_enabled: bool = Field(default=True, alias="VIBERPIT_REWIND_ENABLED")
        # Move to host (D-17) kill switch: off = no engine advertises
        # ``crossHostTransfer`` and POST /api/sessions/{id}/move answers 409
        # MOVE_DISABLED. Nothing in flight is interrupted.
        session_move_enabled: bool = Field(default=True, alias="VIBERPIT_SESSION_MOVE_ENABLED")
        # Live flag settings (D-14) kill switch: off = no engine advertises
        # ``flag_settings``, so fast mode is unavailable, spawns carry no session flags,
        # and a live Claude effort is refused as before D-14. Gates the internal CLI
        # control request apply_flag_settings, per constitution I.
        flag_settings_enabled: bool = Field(default=True,
                                            alias="VIBERPIT_FLAG_SETTINGS_ENABLED")
        # Sandbox for Claude sessions (D-23) kill switch: off = no engine advertises
        # ``sandbox``, no new session defaults to it and turning it on is refused; a
        # session already recorded sandboxed is held (fail closed), and turning it off
        # stays allowed. Gates the internal CLI control request get_sandbox_dialog and a
        # fast-moving CLI surface, per constitution I. Default OFF: shipped dark — the
        # live probe found host blockers (AppArmor bwrap-userns-restrict vs the seccomp
        # helper; proxy sockets under home), which the preflight now reports.
        # see #3367
        sandbox_enabled: bool = Field(default=False, alias="VIBERPIT_SANDBOX_ENABLED")
        # Remote Control kill switch: off = no session is ever bridged to the Claude
        # web / desktop / mobile apps, the settings capability reads false and the UI
        # hides the controls. Gates the internal CLI control request ``remote_control``
        # (an undocumented vendor surface), per constitution I.
        remote_control_enabled: bool = Field(default=True,
                                             alias="VIBERPIT_REMOTE_CONTROL_ENABLED")
        # Remote sessions kill switch (plan 2026-11-25): off = ViberPit never lists,
        # watches, prompts or answers Remote Control sessions started outside it. Reads
        # claude.ai's private sessions API (an undocumented vendor surface), so it ships
        # dark, per constitution I.
        remote_sessions_enabled: bool = Field(default=False,
                                              alias="VIBERPIT_REMOTE_SESSIONS_ENABLED")
        # Archive / delete sync with the Claude apps (plan 2026-12-01), under the switch
        # above: off = a ViberPit session archived or deleted in the Claude app is left
        # running here, and ViberPit never archives (reconcile) or deletes (permanent
        # delete) its own sessions on claude.ai.
        remote_archive_sync_enabled: bool = Field(
            default=True, alias="VIBERPIT_REMOTE_ARCHIVE_SYNC_ENABLED")
        # Parent of every sandboxed session's private temp root (#3367, plan §2.2):
        # ``<parent>/<sha256(session_id)[:12]>/{t,s}``. Outside home, so the proxy
        # sockets in ``s/`` survive the home read-deny; on disk, not the /tmp tmpfs; and
        # short enough for the CLI's 44-byte child-tmpdir limit (checked at spawn).
        sandbox_tmp_parent: str = Field(default="/var/tmp/vpsbx",
                                        alias="VIBERPIT_SANDBOX_TMP_PARENT")
        # Live (not complete/done/ended/archived) children one parent may have at once.
        child_session_cap: int = Field(default=3, alias="VIBERPIT_CHILD_SESSION_CAP")
        # Deepest nesting: 1 = children only, 2 = grandchildren, …
        child_session_max_depth: int = Field(
            default=2, alias="VIBERPIT_CHILD_SESSION_MAX_DEPTH")
        # Error-triage capture (spec 2026-09-07): install the WARNING+ log sink that
        # feeds error_signatures. Off = configure_logging() installs no handler.
        error_sink_enabled: bool = Field(
            default=True, alias="VIBERPIT_ERROR_SINK_ENABLED")
        # Reconciler kill switch (spec 003 Phase B): whether the reconciler is
        # allowed to write back to GitHub (project moves, addBlockedBy, etc.).
        # Defaults off — Phase B lands the schema/read-side before any write path.
        gh_reconcile_enabled: bool = Field(
            default=False, alias="VIBERPIT_GH_RECONCILE_ENABLED")
        # AI assistant (docs/superpowers/specs/2026-09-04-ai-assistant-design.md §4.11).
        # On by default as of the Phase 4 launch (#1076); AppSettings.assistant_enabled overrides.
        assistant_enabled: bool = Field(default=True, alias="VIBERPIT_ASSISTANT_ENABLED")
        assistant_model: str = Field(default="sonnet", alias="VIBERPIT_ASSISTANT_MODEL")
        assistant_idle_s: float = Field(default=900.0, alias="VIBERPIT_ASSISTANT_IDLE_S")
        assistant_max_turns: int = Field(default=30, alias="VIBERPIT_ASSISTANT_MAX_TURNS")
        assistant_max_prompts_per_hour: int = Field(
            default=120, alias="VIBERPIT_ASSISTANT_MAX_PROMPTS_PER_HOUR")
        # Operator tier (v2 spec §7, decision B1): deploy start, host upgrade, account
        # refresh/enable and re-auth kick-off. Default OFF — the blast radius is why
        # they were excluded from v1 — and AppSettings.assistant_operator_tools overrides.
        assistant_operator_tools: bool = Field(
            default=False, alias="VIBERPIT_ASSISTANT_OPERATOR_TOOLS")
        # Which engine the drawer runs on (#1321/#1290). Default Claude: the Codex
        # overlay is implemented and unit-tested, but "the drawer's boundary holds
        # against the real app-server" has only been verified by the Task 9.4 spike,
        # not by an end-to-end acceptance run, so the capability stays gated —
        # constitution I (gate experimental vendor surfaces) and III (verify against
        # the real binary before claiming parity).
        assistant_engine: str = Field(
            default="claude_code", alias="VIBERPIT_ASSISTANT_ENGINE")
        # User-scoped external `ccas2:` bearer tokens (v2 spec §5/§7, Pack O/X, Task 9.5):
        # lets an external client (e.g. `ccswitch mcp`) reach the edge over the tailnet
        # without a browser session. Default OFF — same blast-radius reasoning as the
        # operator tier above; assistant_token_max_days caps how long a minted token
        # may live regardless of the ttlDays the caller requests.
        assistant_external_tokens: bool = Field(
            default=False, alias="VIBERPIT_ASSISTANT_EXTERNAL_TOKENS")
        assistant_token_max_days: int = Field(
            default=90, alias="VIBERPIT_ASSISTANT_TOKEN_MAX_DAYS")
        # Device tokens for the native Android shell (advertised via /api/config
        # `nativeApp`); off hides the capability so the app falls back to web sign-in.
        device_tokens_enabled: bool = Field(
            default=True, alias="VIBERPIT_DEVICE_TOKENS_ENABLED")
        # Proactive watches (v2 spec §4.7, Task 8.3): a per-identity cap on live
        # `NotificationRule` rows created via `watch()`, so a runaway loop can't spam
        # the notification table. Counted against the identity's `assistant` channel.
        assistant_watch_max_per_identity: int = Field(
            default=20, alias="VIBERPIT_ASSISTANT_WATCH_MAX_PER_IDENTITY")

        # No env_file here: __init__ passes _dotenv_file(), which is None under systemd.
        # An empty value is unset: every agent CLI gets this namespace emptied
        # (env_compat.withheld_env, #3386), and its shell must still import the app
        # (`""` is no valid bool or int) — this repo's own tests run there.
        model_config = {"populate_by_name": True, "extra": "ignore", "env_ignore_empty": True}

        @property
        def rules_trust_local_host(self) -> bool:
            """Opt-in trust of the edge host for human-only writes (spec 2026-10-14).

            On = a request from this host that human_gate_via cannot attest is admitted
            as the UI, so a browser on the host can write always-allow rules and profile
            patterns. So can any agent session there: the operator accepts that.
            Deliberately bypasses ``.env``: the edge's working directory is writable by
            the operator's user, so a session could otherwise turn this gate off for
            itself, live, on its next write. Process environment only.
            """
            return _rules_trust_local_host_from_process_env()

        @property
        def tailnet_allowlist_items(self) -> list[str]:
            """Return the tailnet allowlist as a list of non-empty strings."""
            return [item.strip() for item in self.tailnet_allowlist.split(",") if item.strip()]

        @property
        def trusted_proxy_ips_items(self) -> list[str]:
            """Extra peer addresses allowed to assert an identity header."""
            return [item.strip() for item in self.trusted_proxy_ips.split(",") if item.strip()]

        @property
        def reauth_extension_id_items(self) -> list[str] | None:
            """None = use the core default list; [] = disabled; else the configured ids."""
            return opt_csv_items(self.reauth_extension_ids)

        @property
        def android_cert_sha256_items(self) -> list[str] | None:
            """None = use the release default; [] = publish none; else the configured prints."""
            return opt_csv_items(self.android_cert_sha256)

        @property
        def reauth_cookie_host_items(self) -> list[str] | None:
            """None = use the core default list; [] = no cookies; else the configured hosts."""
            return opt_csv_items(self.reauth_cookie_hosts)

        @property
        def fleet_hosts_map(self) -> dict[str, str]:
            """Return {name: endpoint} parsed from VIBERPIT_FLEET_HOSTS.

            Splits on the first '=' only so endpoints containing '=' (query strings,
            base64) are preserved correctly.
            """
            result: dict[str, str] = {}
            for item in self.fleet_hosts.split(","):
                item = item.strip()
                if "=" not in item:
                    continue
                name, _, endpoint = item.partition("=")
                name = name.strip()
                endpoint = endpoint.strip()
                if name and endpoint:
                    result[name] = endpoint
            return result

    def get_settings() -> Settings:
        return Settings()

except ImportError:  # pragma: no cover — fallback if pydantic-settings unavailable
    import dataclasses

    @dataclasses.dataclass
    class Settings:  # type: ignore[no-redef]
        host: str = dataclasses.field(
            default_factory=lambda: os.environ.get("VIBERPIT_HOST", "127.0.0.1")
        )
        port: int = dataclasses.field(
            default_factory=lambda: int(os.environ.get("VIBERPIT_PORT", "8787"))
        )
        db_url: str = dataclasses.field(
            default_factory=lambda: os.environ.get(
                "VIBERPIT_DB_URL",
                f"sqlite+aiosqlite:///{Path.home() / '.claude-accounts' / 'ccswitch.db'}",
            )
        )
        master_key: str | None = dataclasses.field(
            default_factory=lambda: os.environ.get("VIBERPIT_MASTER_KEY")
        )
        session_secret: str | None = dataclasses.field(
            default_factory=lambda: os.environ.get("VIBERPIT_SESSION_SECRET")
        )
        tailnet_allowlist: str = dataclasses.field(
            default_factory=lambda: os.environ.get("VIBERPIT_TAILNET_ALLOWLIST", "")
        )
        trusted_proxy_ips: str = dataclasses.field(
            default_factory=lambda: os.environ.get("VIBERPIT_TRUSTED_PROXY_IPS", "")
        )
        exposure: str = dataclasses.field(
            default_factory=lambda: os.environ.get("VIBERPIT_EXPOSURE", "tailnet")
        )
        webauthn_enabled: bool = dataclasses.field(
            default_factory=lambda: os.environ.get(
                "VIBERPIT_WEBAUTHN_ENABLED", "false").lower() in ("1", "true", "yes", "on")
        )
        session_idle_s: int = dataclasses.field(
            default_factory=lambda: int(os.environ.get("VIBERPIT_SESSION_IDLE_S", "28800"))
        )
        github_app_id: int | None = dataclasses.field(
            default_factory=lambda: (
                int(os.environ["VIBERPIT_GITHUB_APP_ID"])
                if os.environ.get("VIBERPIT_GITHUB_APP_ID") else None))
        github_app_installation_id: int | None = dataclasses.field(
            default_factory=lambda: (
                int(os.environ["VIBERPIT_GITHUB_APP_INSTALLATION_ID"])
                if os.environ.get("VIBERPIT_GITHUB_APP_INSTALLATION_ID") else None))
        github_app_private_key_path: str | None = dataclasses.field(
            default_factory=lambda: os.environ.get("VIBERPIT_GITHUB_APP_PRIVATE_KEY_PATH"))
        repo_root: str = dataclasses.field(
            default_factory=lambda: os.environ.get(
                "VIBERPIT_REPO_ROOT",
                str(Path.home() / "GitHub"),
            )
        )
        reauth_display: str = dataclasses.field(
            default_factory=lambda: os.environ.get("VIBERPIT_REAUTH_DISPLAY", "")
        )
        chrome_profile: str = dataclasses.field(
            default_factory=lambda: os.environ.get("VIBERPIT_CHROME_PROFILE") or str(_reauth_chrome_profile_default())
        )
        reauth_extension_ids: str | None = dataclasses.field(
            default_factory=lambda: os.environ.get("VIBERPIT_REAUTH_EXTENSIONS")
        )
        reauth_cookie_hosts: str | None = dataclasses.field(
            default_factory=lambda: os.environ.get("VIBERPIT_REAUTH_COOKIE_HOSTS")
        )
        reauth_copy_login_data: bool = dataclasses.field(
            default_factory=lambda: os.environ.get("VIBERPIT_REAUTH_COPY_LOGIN_DATA", "false").lower() in ("1", "true", "yes", "on")
        )
        reauth_timeout_s: float = dataclasses.field(
            default_factory=lambda: float(os.environ.get("VIBERPIT_REAUTH_TIMEOUT_S", "900"))
        )
        enable_xvfb: bool = dataclasses.field(
            default_factory=lambda: os.environ.get("VIBERPIT_ENABLE_XVFB", "false").lower() in ("1","true","yes","on")
        )
        native_display_enabled: bool = dataclasses.field(
            default_factory=lambda: os.environ.get("VIBERPIT_NATIVE_DISPLAY_ENABLED", "true").lower() in ("1","true","yes","on")
        )
        # Empty = discover the live desktop (server/sessions/desktop_session.py).
        native_display: str = dataclasses.field(
            default_factory=lambda: os.environ.get("VIBERPIT_NATIVE_DISPLAY", "")
        )
        # auto|wayland|x11 — auto = Wayland-native browsers on a Wayland desktop.
        native_browser_platform: str = dataclasses.field(
            default_factory=lambda: os.environ.get("VIBERPIT_NATIVE_BROWSER_PLATFORM", "auto")
        )
        enable_adoption: bool = dataclasses.field(
            default_factory=lambda: os.environ.get("VIBERPIT_ENABLE_ADOPTION", "false").lower() in ("1","true","yes","on")
        )
        display_start: int = dataclasses.field(
            default_factory=lambda: int(os.environ.get("VIBERPIT_DISPLAY_START", "100"))
        )
        display_count: int = dataclasses.field(
            default_factory=lambda: int(os.environ.get("VIBERPIT_DISPLAY_COUNT", "12"))
        )
        max_browsers: int = dataclasses.field(
            default_factory=lambda: int(os.environ.get("VIBERPIT_MAX_BROWSERS", "6"))
        )
        xvfb_resolution: str = dataclasses.field(
            default_factory=lambda: os.environ.get("VIBERPIT_XVFB_RESOLUTION", "1280x800x24")
        )
        chromium_no_sandbox: bool = dataclasses.field(
            default_factory=lambda: os.environ.get("VIBERPIT_CHROMIUM_NO_SANDBOX", "false").lower() in ("1","true","yes","on")
        )
        browser_liveness_s: float = dataclasses.field(
            default_factory=lambda: float(os.environ.get("VIBERPIT_BROWSER_LIVENESS_S", "0.3"))
        )
        x11_ready_timeout_s: float = dataclasses.field(
            default_factory=lambda: float(os.environ.get("VIBERPIT_X11_READY_TIMEOUT_S", "10"))
        )
        enable_copilot: bool = dataclasses.field(
            default_factory=lambda: os.environ.get("VIBERPIT_ENABLE_COPILOT", "false").lower() in ("1","true","yes","on")
        )
        claude_in_chrome_enabled: bool = dataclasses.field(
            default_factory=lambda: os.environ.get("VIBERPIT_ENABLE_CLAUDE_IN_CHROME", "false").lower() in ("1","true","yes","on")
        )
        copilot_port_base: int = dataclasses.field(
            default_factory=lambda: int(os.environ.get("VIBERPIT_COPILOT_PORT_BASE", "4142"))
        )
        copilot_port_count: int = dataclasses.field(
            default_factory=lambda: int(os.environ.get("VIBERPIT_COPILOT_PORT_COUNT", "8"))
        )
        copilot_idle_grace_s: float = dataclasses.field(
            default_factory=lambda: float(os.environ.get("VIBERPIT_COPILOT_IDLE_GRACE_S", "300.0"))
        )
        host_platforms: str = dataclasses.field(
            default_factory=lambda: os.environ.get("VIBERPIT_HOST_PLATFORMS", "")
        )
        display_bridge_enabled: bool = dataclasses.field(
            default_factory=lambda: os.environ.get("VIBERPIT_DISPLAY_BRIDGE_ENABLED", "true").lower() in ("1","true","yes","on")
        )
        display_bridge_accept_from: str = dataclasses.field(
            default_factory=lambda: os.environ.get("VIBERPIT_DISPLAY_BRIDGE_ACCEPT_FROM", "")
        )
        display_bridge_x11: bool = dataclasses.field(
            default_factory=lambda: os.environ.get("VIBERPIT_DISPLAY_BRIDGE_X11", "true").lower() in ("1","true","yes","on")
        )
        display_bridge_start_timeout_s: float = dataclasses.field(
            default_factory=lambda: float(os.environ.get("VIBERPIT_DISPLAY_BRIDGE_START_TIMEOUT_S", "15.0"))
        )
        display_bridge_grace_s: float = dataclasses.field(
            default_factory=lambda: float(os.environ.get("VIBERPIT_DISPLAY_BRIDGE_GRACE_S", "60.0"))
        )
        windows_vm_ssh_host: str = dataclasses.field(
            default_factory=lambda: os.environ.get("VIBERPIT_WINDOWS_VM_SSH_HOST", "win11")
        )
        host_platform_guide_windows: str | None = dataclasses.field(
            default_factory=lambda: os.environ.get("VIBERPIT_HOST_PLATFORM_GUIDE_WINDOWS") or None
        )
        codex_enabled: bool = dataclasses.field(
            default_factory=lambda: os.environ.get("VIBERPIT_CODEX_ENABLED", "false").lower() in ("1","true","yes","on")
        )
        codex_external_auth_enabled: bool = dataclasses.field(
            default_factory=lambda: os.environ.get("VIBERPIT_CODEX_EXTERNAL_AUTH_ENABLED", "false").lower() in ("1","true","yes","on")
        )
        codex_automations_enabled: bool = dataclasses.field(
            default_factory=lambda: os.environ.get("VIBERPIT_CODEX_AUTOMATIONS_ENABLED", "false").lower() in ("1","true","yes","on")
        )
        codex_bin: str = dataclasses.field(
            default_factory=lambda: os.environ.get("VIBERPIT_CODEX_BIN", "codex")
        )
        codex_supported_versions: str = dataclasses.field(
            default_factory=lambda: os.environ.get("VIBERPIT_CODEX_SUPPORTED_VERSIONS", "")
        )
        codex_idle_grace_s: float = dataclasses.field(
            default_factory=lambda: float(os.environ.get("VIBERPIT_CODEX_IDLE_GRACE_S", "300.0"))
        )
        codex_auth_sync_lease_s: float = dataclasses.field(
            default_factory=lambda: float(os.environ.get("VIBERPIT_CODEX_AUTH_SYNC_LEASE_S", "900.0"))
        )
        codex_auth_sync_interval_s: float = dataclasses.field(
            default_factory=lambda: float(os.environ.get("VIBERPIT_CODEX_AUTH_SYNC_INTERVAL_S", "300.0"))
        )
        codex_model_cache_s: float = dataclasses.field(
            default_factory=lambda: float(os.environ.get("VIBERPIT_CODEX_MODEL_CACHE_S", "300.0"))
        )
        codex_quota_cache_s: float = dataclasses.field(
            default_factory=lambda: float(os.environ.get("VIBERPIT_CODEX_QUOTA_CACHE_S", "60.0"))
        )
        android_cert_sha256: str | None = dataclasses.field(
            default_factory=lambda: os.environ.get("VIBERPIT_ANDROID_CERT_SHA256")
        )
        enable_stt: bool = dataclasses.field(
            default_factory=lambda: os.environ.get("VIBERPIT_ENABLE_STT", "false").lower() in ("1","true","yes","on")
        )
        stt_model: str = dataclasses.field(
            default_factory=lambda: os.environ.get("VIBERPIT_STT_MODEL", "base.en")
        )
        stt_cpu_threads: int = dataclasses.field(
            default_factory=lambda: int(os.environ.get("VIBERPIT_STT_CPU_THREADS", "4"))
        )
        stt_tick_s: float = dataclasses.field(
            default_factory=lambda: float(os.environ.get("VIBERPIT_STT_TICK_S", "1.0"))
        )
        stt_max_concurrent: int = dataclasses.field(
            default_factory=lambda: int(os.environ.get("VIBERPIT_STT_MAX_CONCURRENT", "3"))
        )
        stt_max_session_s: float = dataclasses.field(
            default_factory=lambda: float(os.environ.get("VIBERPIT_STT_MAX_SESSION_S", "600.0"))
        )
        log_level: str = dataclasses.field(
            default_factory=lambda: os.environ.get("VIBERPIT_LOG_LEVEL", "INFO")
        )
        log_dir: str = dataclasses.field(
            default_factory=lambda: os.environ.get("VIBERPIT_LOG_DIR") or default_log_dir()
        )
        client_log_level: str = dataclasses.field(
            default_factory=lambda: os.environ.get("VIBERPIT_CLIENT_LOG_LEVEL", "warn")
        )
        web_vitals_enabled: bool = dataclasses.field(
            default_factory=lambda: os.environ.get(
                "VIBERPIT_WEB_VITALS_ENABLED", "true").lower() in ("1", "true", "yes", "on")
        )
        web_vitals_retention_days: int = dataclasses.field(
            default_factory=lambda: int(os.environ.get("VIBERPIT_WEB_VITALS_RETENTION_DAYS", "30"))
        )
        archive_home: str | None = dataclasses.field(
            default_factory=lambda: os.environ.get("VIBERPIT_ARCHIVE_HOME")
        )
        fleet_hosts: str = dataclasses.field(
            default_factory=lambda: os.environ.get("VIBERPIT_FLEET_HOSTS", "")
        )
        model_approval_action: str = dataclasses.field(
            default_factory=lambda: os.environ.get("VIBERPIT_MODEL_APPROVAL_ACTION", "require_approval")
        )
        model_approval_denylist: str = dataclasses.field(
            default_factory=lambda: os.environ.get("VIBERPIT_MODEL_APPROVAL_DENYLIST", "fable")
        )
        self_model_switch_enabled: bool = dataclasses.field(
            default_factory=lambda: os.environ.get("VIBERPIT_SELF_MODEL_SWITCH_ENABLED", "true").lower() in ("1","true","yes","on")
        )
        self_model_switch_cap: int = dataclasses.field(
            default_factory=lambda: int(v) if (v := os.environ.get("VIBERPIT_SELF_MODEL_SWITCH_CAP", "")) and v.isdigit() else 3
        )
        gate_autoresolve_enabled: bool = dataclasses.field(
            default_factory=lambda: os.environ.get("VIBERPIT_GATE_AUTORESOLVE_ENABLED", "true").lower() in ("1", "true", "yes", "on")
        )
        capacity_governor_enabled: bool = dataclasses.field(
            default_factory=lambda: os.environ.get("VIBERPIT_CAPACITY_GOVERNOR_ENABLED", "true").lower() in ("1", "true", "yes", "on")
        )
        automation_host_routing_enabled: bool = dataclasses.field(
            default_factory=lambda: os.environ.get("VIBERPIT_AUTOMATION_HOST_ROUTING_ENABLED", "true").lower() in ("1", "true", "yes", "on")
        )
        session_tools_enabled: bool = dataclasses.field(
            default_factory=lambda: os.environ.get("VIBERPIT_SESSION_TOOLS_ENABLED", "true").lower() in ("1", "true", "yes", "on")
        )
        permission_rules_enabled: bool = dataclasses.field(
            default_factory=lambda: os.environ.get("VIBERPIT_PERMISSION_RULES_ENABLED", "true").lower() in ("1", "true", "yes", "on")
        )
        mcp_status_enabled: bool = dataclasses.field(
            default_factory=lambda: os.environ.get("VIBERPIT_MCP_STATUS_ENABLED", "true").lower() in ("1", "true", "yes", "on")
        )
        mcp_scope_enabled: bool = dataclasses.field(
            default_factory=lambda: os.environ.get("VIBERPIT_MCP_SCOPE_ENABLED", "true").lower() in ("1", "true", "yes", "on")
        )
        dev_server_detect_enabled: bool = dataclasses.field(
            default_factory=lambda: os.environ.get("VIBERPIT_DEV_SERVER_DETECT_ENABLED", "true").lower() in ("1", "true", "yes", "on")
        )
        dev_server_docker_enabled: bool = dataclasses.field(
            default_factory=lambda: os.environ.get("VIBERPIT_DEV_SERVER_DOCKER_ENABLED", "false").lower() in ("1", "true", "yes", "on")
        )
        dev_server_docker_socket: str = dataclasses.field(
            default_factory=lambda: os.environ.get("VIBERPIT_DEV_SERVER_DOCKER_SOCKET", "/var/run/docker.sock")
        )
        plugin_install_enabled: bool = dataclasses.field(
            default_factory=lambda: os.environ.get("VIBERPIT_PLUGIN_INSTALL_ENABLED", "true").lower() in ("1", "true", "yes", "on")
        )
        mcp_oauth_refresh_enabled: bool = dataclasses.field(
            default_factory=lambda: os.environ.get("VIBERPIT_MCP_OAUTH_REFRESH_ENABLED", "true").lower() in ("1", "true", "yes", "on")
        )
        public_origin: str | None = dataclasses.field(
            default_factory=lambda: public_origin_or_none(os.environ.get("VIBERPIT_PUBLIC_ORIGIN"))
        )
        allowed_origins: str = dataclasses.field(
            default_factory=lambda: os.environ.get("VIBERPIT_ALLOWED_ORIGINS", "")
        )
        session_feedback_cap: int = dataclasses.field(
            default_factory=lambda: int(v) if (v := os.environ.get("VIBERPIT_SESSION_FEEDBACK_CAP", "")) and v.isdigit() else 3
        )
        child_sessions_enabled: bool = dataclasses.field(
            default_factory=lambda: os.environ.get("VIBERPIT_CHILD_SESSIONS_ENABLED", "true").lower() in ("1", "true", "yes", "on")
        )
        fork_enabled: bool = dataclasses.field(
            default_factory=lambda: os.environ.get("VIBERPIT_FORK_ENABLED", "true").lower() in ("1", "true", "yes", "on")
        )
        rewind_enabled: bool = dataclasses.field(
            default_factory=lambda: os.environ.get("VIBERPIT_REWIND_ENABLED", "true").lower() in ("1", "true", "yes", "on")
        )
        session_move_enabled: bool = dataclasses.field(
            default_factory=lambda: os.environ.get("VIBERPIT_SESSION_MOVE_ENABLED", "true").lower() in ("1", "true", "yes", "on")
        )
        flag_settings_enabled: bool = dataclasses.field(
            default_factory=lambda: os.environ.get("VIBERPIT_FLAG_SETTINGS_ENABLED", "true").lower() in ("1", "true", "yes", "on")
        )
        sandbox_enabled: bool = dataclasses.field(  # default OFF (shipped dark); see #3367
            default_factory=lambda: os.environ.get("VIBERPIT_SANDBOX_ENABLED", "false").lower() in ("1", "true", "yes", "on")
        )
        remote_control_enabled: bool = dataclasses.field(
            default_factory=lambda: os.environ.get("VIBERPIT_REMOTE_CONTROL_ENABLED", "true").lower() in ("1", "true", "yes", "on")
        )
        remote_sessions_enabled: bool = dataclasses.field(  # default OFF (shipped dark)
            default_factory=lambda: os.environ.get("VIBERPIT_REMOTE_SESSIONS_ENABLED", "false").lower() in ("1", "true", "yes", "on")
        )
        remote_archive_sync_enabled: bool = dataclasses.field(  # plan 2026-12-01
            default_factory=lambda: os.environ.get("VIBERPIT_REMOTE_ARCHIVE_SYNC_ENABLED", "true").lower() in ("1", "true", "yes", "on")
        )
        sandbox_tmp_parent: str = dataclasses.field(
            default_factory=lambda: os.environ.get("VIBERPIT_SANDBOX_TMP_PARENT") or "/var/tmp/vpsbx"
        )
        child_session_cap: int = dataclasses.field(
            default_factory=lambda: int(v) if (v := os.environ.get("VIBERPIT_CHILD_SESSION_CAP", "")) and v.isdigit() else 3
        )
        child_session_max_depth: int = dataclasses.field(
            default_factory=lambda: int(v) if (v := os.environ.get("VIBERPIT_CHILD_SESSION_MAX_DEPTH", "")) and v.isdigit() else 2
        )
        error_sink_enabled: bool = dataclasses.field(
            default_factory=lambda: os.environ.get("VIBERPIT_ERROR_SINK_ENABLED", "true").lower() in ("1", "true", "yes", "on")
        )
        gh_reconcile_enabled: bool = dataclasses.field(
            default_factory=lambda: os.environ.get("VIBERPIT_GH_RECONCILE_ENABLED", "false").lower() in ("1", "true", "yes", "on")
        )
        assistant_enabled: bool = dataclasses.field(
            default_factory=lambda: os.environ.get("VIBERPIT_ASSISTANT_ENABLED", "true").lower() in ("1", "true", "yes", "on")
        )
        assistant_model: str = dataclasses.field(
            default_factory=lambda: os.environ.get("VIBERPIT_ASSISTANT_MODEL", "sonnet")
        )
        assistant_idle_s: float = dataclasses.field(
            default_factory=lambda: float(os.environ.get("VIBERPIT_ASSISTANT_IDLE_S", "900.0"))
        )
        assistant_max_turns: int = dataclasses.field(
            default_factory=lambda: int(os.environ.get("VIBERPIT_ASSISTANT_MAX_TURNS", "30"))
        )
        assistant_max_prompts_per_hour: int = dataclasses.field(
            default_factory=lambda: int(os.environ.get("VIBERPIT_ASSISTANT_MAX_PROMPTS_PER_HOUR", "120"))
        )
        assistant_operator_tools: bool = dataclasses.field(
            default_factory=lambda: os.environ.get("VIBERPIT_ASSISTANT_OPERATOR_TOOLS", "false").lower() in ("1", "true", "yes", "on")
        )
        assistant_engine: str = dataclasses.field(
            default_factory=lambda: os.environ.get("VIBERPIT_ASSISTANT_ENGINE", "claude_code")
        )
        assistant_external_tokens: bool = dataclasses.field(
            default_factory=lambda: os.environ.get("VIBERPIT_ASSISTANT_EXTERNAL_TOKENS", "false").lower() in ("1", "true", "yes", "on")
        )
        assistant_token_max_days: int = dataclasses.field(
            default_factory=lambda: int(os.environ.get("VIBERPIT_ASSISTANT_TOKEN_MAX_DAYS", "90"))
        )
        device_tokens_enabled: bool = dataclasses.field(
            default_factory=lambda: os.environ.get("VIBERPIT_DEVICE_TOKENS_ENABLED", "true").lower() in ("1", "true", "yes", "on")
        )
        assistant_watch_max_per_identity: int = dataclasses.field(
            default_factory=lambda: int(os.environ.get("VIBERPIT_ASSISTANT_WATCH_MAX_PER_IDENTITY", "20"))
        )

        @property
        def rules_trust_local_host(self) -> bool:
            # Process environment only, never .env; see the pydantic Settings property.
            return _rules_trust_local_host_from_process_env()

        @property
        def tailnet_allowlist_items(self) -> list[str]:
            return [item.strip() for item in self.tailnet_allowlist.split(",") if item.strip()]

        @property
        def trusted_proxy_ips_items(self) -> list[str]:
            """Extra peer addresses allowed to assert an identity header."""
            return [item.strip() for item in self.trusted_proxy_ips.split(",") if item.strip()]

        @property
        def reauth_extension_id_items(self) -> list[str] | None:
            return opt_csv_items(self.reauth_extension_ids)

        @property
        def android_cert_sha256_items(self) -> list[str] | None:
            """None = use the release default; [] = publish none; else the configured prints."""
            return opt_csv_items(self.android_cert_sha256)

        @property
        def reauth_cookie_host_items(self) -> list[str] | None:
            return opt_csv_items(self.reauth_cookie_hosts)

        @property
        def fleet_hosts_map(self) -> dict[str, str]:
            result: dict[str, str] = {}
            for item in self.fleet_hosts.split(","):
                item = item.strip()
                if "=" not in item:
                    continue
                name, _, endpoint = item.partition("=")
                name = name.strip()
                endpoint = endpoint.strip()
                if name and endpoint:
                    result[name] = endpoint
            return result

    def get_settings() -> Settings:  # type: ignore[misc]
        # The dataclass reads os.environ in its default_factory calls, i.e. during
        # __init__ — mirror before constructing, as the pydantic branch does.
        mirror_legacy_env()
        return Settings()


# File-only config: the webhook URL for outbound push notifications (ntfy / generic).
# Never web-writable; never logged in full.
PUSH_WEBHOOK_URL: str | None = (os.environ.get("VIBERPIT_PUSH_WEBHOOK_URL") or "").strip() or None

VAPID_PRIVATE_KEY: str | None = (os.environ.get("VIBERPIT_VAPID_PRIVATE_KEY") or "").strip() or None
VAPID_PUBLIC_KEY: str | None = (os.environ.get("VIBERPIT_VAPID_PUBLIC_KEY") or "").strip() or None
VAPID_SUBJECT: str = (os.environ.get("VIBERPIT_VAPID_SUBJECT") or "").strip() or f"mailto:{brand.SLUG}@localhost"
