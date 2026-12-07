"""Compose a per-account CLAUDE_CONFIG_DIR: symlink mirror of ~/.claude + real creds."""
import ctypes
import errno
import functools
import logging
import os
import shutil
import time
from pathlib import Path

from . import fleet_role, paths
from .creds import (capture_cfg_mcp, compose_credentials, publish_mcp, publishable_store, pushed_drop_keys,
                    read_credentials, read_json, read_shared_mcp, write_json_secure)

log = logging.getLogger(__name__)

CREDENTIALS_NAME = ".credentials.json"
CLAUDE_JSON_NAME = ".claude.json"

# Only these names from shared_base() are symlinked into the per-account cfg dir.
# Everything else (sessions/, tasks/, .credentials.json, .claude.json, …)
# stays isolated to each account.  (Principle VI — no over-sharing.)
# `file-history` (D-9 rewind) holds the CLI's file-checkpoint backups, not credentials:
# shared so a session rotated onto another account can still restore its files (a
# private copy makes that rewind silently partial — D-9 verification spike §4).
# `CLAUDE.md` (D-13) is the user memory file: the CLI reads it from
# $CLAUDE_CONFIG_DIR/CLAUDE.md, never from HOME, so without the link no account loads the
# operator's instructions as user memory (D-13 verification spike §1/§2).
# `output-styles` (D-16a) holds the user's custom output styles; the CLI reads them from
# $CLAUDE_CONFIG_DIR/output-styles, so without the link a style reaches one account only.
# `skills` and `agents` hold the user's own skills and subagent definitions; the CLI reads
# them from $CLAUDE_CONFIG_DIR/{skills,agents}, so without the link they reach one account only.
SHARE_ALLOWLIST = {"plugins", "commands", "settings.json", "settings.local.json", "projects",
                   "file-history", "CLAUDE.md", "output-styles", "skills", "agents"}

# Allowlisted DIRECTORIES the CLI creates on demand and that must be shared from an
# account's first spawn: created in shared_base() when missing, and an account's real
# copy (written by an interactive run before it was shared) is merged into the shared
# one rather than deleted when the link replaces it.
SHARED_STATE_DIRS = {"file-history"}

# Allowlisted user-authored FILES. An account's real copy (an interactive run's /memory)
# is user content: kept private, never deleted, never merged — the link simply is not
# made for that account. The link IS made while the shared file is still missing: the CLI
# treats a dangling user-memory link as absent (pinned by
# server/tests/test_memory_cli_contract.py), so a shared file created later reaches every
# account with no recompose, and nothing ever invents an empty shared file.
SHARED_USER_FILES = {"CLAUDE.md"}

# Allowlisted user-authored DIRECTORIES. Linked only once the shared dir exists (nothing
# invents it); an account's real copy is user content — kept private, never deleted, never
# merged — exactly like a private SHARED_USER_FILES entry.
SHARED_USER_DIRS = {"output-styles", "skills", "agents"}


def private_user_dirs(name: str) -> set[str]:
    """Names in SHARED_USER_DIRS that account *name* holds as a real (non-link) dir."""
    cfg_dir = paths.account_cfg_dir(name)
    return {d for d in SHARED_USER_DIRS
            if (cfg_dir / d).is_dir() and not (cfg_dir / d).is_symlink()}


_AT_FDCWD = -100
_RENAME_NOREPLACE = 1


@functools.cache
def _renameat2():
    """libc ``renameat2``, or None where libc lacks it (glibc < 2.28, non-glibc)."""
    try:
        fn = ctypes.CDLL(None, use_errno=True).renameat2
    except (OSError, AttributeError):
        return None
    fn.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    fn.restype = ctypes.c_int
    return fn


def _rename_noreplace(src: Path, dst: Path) -> None:
    """Rename *src* to *dst*, never replacing an existing *dst*.

    ``renameat2(RENAME_NOREPLACE)`` makes the refusal atomic: ``FileExistsError`` when
    *dst* exists, ``FileNotFoundError`` when *src* is gone, other ``OSError``s (EXDEV
    across an sshfs boundary, …) as raised. Where the kernel, the filesystem (ENOSYS /
    EINVAL — some FUSE mounts) or libc cannot do it, it falls back to an exists-check
    plus ``os.rename``. That fallback keeps one residual race: a *dst* created between
    the check and the rename is refused if it is a non-empty directory (ENOTEMPTY /
    EEXIST), but an EMPTY directory, or a file, created in that window is replaced.
    """
    fn = _renameat2()
    if fn is not None:
        if fn(_AT_FDCWD, os.fsencode(src), _AT_FDCWD, os.fsencode(dst), _RENAME_NOREPLACE) == 0:
            return
        err = ctypes.get_errno()
        if err not in (errno.ENOSYS, errno.EINVAL):
            raise OSError(err, os.strerror(err), str(src), None, str(dst))
    # Source first, as renameat2 reports it: a vanished source is FileNotFoundError (the
    # entry another composer already moved), never mistaken for a collision.
    if not os.path.lexists(src):
        raise FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT), str(src))
    if os.path.lexists(dst):
        raise FileExistsError(errno.EEXIST, os.strerror(errno.EEXIST), str(dst))
    os.rename(src, dst)


def _merge_into_shared(private: Path, shared: Path, account: str) -> bool:
    """Move every entry of the real dir *private* into *shared*, never deleting or
    replacing anything; True when every entry was moved (or already gone).

    Safe against a concurrent composer (two spawns on one host, or dobby and rocky over
    sshfs): each entry moves with a no-replace rename, so an entry another composer
    already moved (FileNotFoundError) is skipped, and one that appeared in *shared*
    meanwhile (EEXIST/ENOTEMPTY) or a cross-device move (EXDEV) stops the merge with
    the private dir kept. A name present on both sides up front cannot be merged
    without overwriting one, so nothing moves."""
    try:
        children = list(private.iterdir())
    except FileNotFoundError:
        return False
    collisions = sorted(c.name for c in children if os.path.lexists(shared / c.name))
    if collisions:
        log.info("configdir.share_kept_private account=%s entry=%s collisions=%s",
                 account, private.name, collisions)
        return False
    for child in children:
        try:
            _rename_noreplace(child, shared / child.name)
        except FileNotFoundError:
            continue  # another composer already moved it
        except OSError as exc:
            if exc.errno in (errno.EXDEV, errno.EEXIST, errno.ENOTEMPTY):
                log.info("configdir.share_kept_private account=%s entry=%s child=%s "
                         "errno=%s", account, private.name, child.name,
                         errno.errorcode.get(exc.errno or 0, exc.errno))
                return False
            raise
    return True


def reconcile_links(name: str) -> None:
    """Idempotently symlink ONLY the share-allowlist entries from shared_base() into cfg/<name>.

    Never symlinks .credentials.json or .claude.json; never symlinks entries not in
    SHARE_ALLOWLIST even if they exist in shared_base().

    Also prunes stale over-share symlinks: any symlink inside the cfg dir whose target
    resolves inside shared_base() but whose name is NOT in SHARE_ALLOWLIST is removed.
    This corrects cfg dirs composed by older code that symlinked sessions/, agents/, etc.
    """
    cfg_dir = paths.account_cfg_dir(name)
    cfg_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(cfg_dir, 0o700)
    base = paths.shared_base()
    base_resolved = base.resolve()

    # --- prune stale over-share symlinks -----------------------------------------
    # Entries that are protected real files — never touch these.
    _PROTECTED = {CREDENTIALS_NAME, CLAUDE_JSON_NAME}

    for child in cfg_dir.iterdir():
        if child.name in _PROTECTED:
            continue
        if child.name in SHARE_ALLOWLIST:
            continue
        if not child.is_symlink():
            continue
        # It's a symlink whose name is not on the allowlist. Check whether its
        # target resolves inside shared_base() — i.e. it's a stale over-share.
        try:
            target_resolved = Path(os.readlink(child)).resolve()
        except OSError:
            continue
        # target_resolved is inside base_resolved if base_resolved is one of its parents
        # (or equal to it, for the exact shared_base dir itself)
        try:
            target_resolved.relative_to(base_resolved)
        except ValueError:
            continue  # target is NOT under shared_base — leave it alone
        # Stale over-share: remove.
        child.unlink()

    # --- ensure allowlist symlinks ------------------------------------------------
    for entry_name in SHARE_ALLOWLIST:
        source = base / entry_name
        if entry_name in SHARED_STATE_DIRS and not source.exists() and not source.is_symlink():
            source.mkdir(mode=0o700, parents=True, exist_ok=True)
        if not source.exists() and entry_name not in SHARED_USER_FILES:
            continue  # only symlink entries that actually exist in shared_base
        link = cfg_dir / entry_name
        if link.is_symlink():
            current = Path(os.readlink(link))
            if current == source:
                continue  # already correct — nothing to do
            # Logged: a link re-pointed on every compose means two hosts disagree on
            # shared_base(). missing_ok — another composer may have removed it already.
            log.info("configdir.relinked account=%s entry=%s from=%s to=%s",
                     name, entry_name, current, source)
            link.unlink(missing_ok=True)
        elif link.exists():
            if entry_name in SHARED_USER_FILES or entry_name in SHARED_USER_DIRS:
                log.info("configdir.share_kept_private account=%s entry=%s "
                         "reason=private_file", name, entry_name)
                continue
            if entry_name in SHARED_STATE_DIRS:
                # Never delete state: merge, then remove only an EMPTY dir. A dir the
                # CLI refilled mid-merge (ENOTEMPTY) or a collision stays private; the
                # next compose finishes the job.
                if not link.is_dir():
                    log.info("configdir.share_kept_private account=%s entry=%s "
                             "reason=not_a_directory", name, entry_name)
                    continue
                if not _merge_into_shared(link, source, name):
                    continue
                try:
                    os.rmdir(link)
                except OSError:
                    continue
            # a real file/dir shadowing the shared entry — remove so the symlink wins
            elif link.is_dir() and not link.is_symlink():
                shutil.rmtree(link)
            else:
                link.unlink()
        # Defense in depth: never create a link that points at itself or into the
        # account store — that is the symlink loop this guards against. shared_base()
        # already excludes account dirs; this holds even if a caller passes a bad base.
        source_resolved = source.resolve()
        if source_resolved == link.resolve():
            continue
        try:
            source_resolved.relative_to(paths.cfg_root().resolve())
            continue  # source is inside the account store — refuse to mirror from it
        except ValueError:
            pass
        try:
            link.symlink_to(source)
        except FileExistsError:
            if (entry_name not in SHARED_STATE_DIRS and entry_name not in SHARED_USER_FILES
                    and entry_name not in SHARED_USER_DIRS):
                raise
            # The CLI (or another composer) recreated the entry after the merge emptied
            # it, or wrote a private CLAUDE.md since the check: never fail the spawn over
            # it — the next compose finishes the job (or keeps the private file).
            continue


def overlay_shared_claude_json(base: dict) -> dict:
    """Overlay the shared allowlist keys (mcpServers, projects, allowedTools) from
    store/claude.shared.json onto *base* in place and return it. The one overlay both
    ``compose_claude_json`` and a scratch-mirror consumer (the MCP probe) apply."""
    shared_path = paths.shared_claude_json_path()
    if shared_path.exists():
        shared: dict = read_json(shared_path)
        for key in ("mcpServers", "projects", "allowedTools"):
            if key in shared:
                base[key] = shared[key]
    return base


def compose_claude_json(name: str) -> dict:
    """Build the per-account .claude.json content.

    Priority (highest → lowest):
    1. Start from the per-account captured file (store/<name>.claude.json) if it exists.
       This preserves the correct oauthAccount / userID / local caches for this account.
    2. If no per-account file (migration path), fall back to the real global ~/.claude.json.
    3. If neither exists, start from an empty dict (launch will still work; identity just
       won't be pre-populated until the user logs in once).

    Then OVERLAY the shared allowlist keys (mcpServers, projects, allowedTools) from
    store/claude.shared.json so that MCP servers and project trust are shared across accounts.
    """
    per_account = paths.store_claude_json_path(name)
    if per_account.exists():
        base: dict = read_json(per_account)
    else:
        global_path = paths.global_claude_json()
        base = read_json(global_path) if global_path.exists() else {}

    overlay_shared_claude_json(base)

    # Mark the account as onboarded so an INTERACTIVE `claude` session doesn't re-run
    # the login/onboarding chooser. The account is already authenticated (it has a
    # stored oauthAccount + credentials); the `claude auth login` capture omits these
    # onboarding flags, which a `claude -p` run ignores but an interactive session does not.
    base["hasCompletedOnboarding"] = True
    g = paths.global_claude_json()
    if g.exists():
        gj = read_json(g)
        if gj.get("lastOnboardingVersion") and not base.get("lastOnboardingVersion"):
            base["lastOnboardingVersion"] = gj["lastOnboardingVersion"]

    return base


def trust_project(name: str, cwd: str, *, disabled_mcp: list[str] | None = None) -> None:
    """Idempotently mark a project directory as trusted in the per-account .claude.json.

    Sets hasTrustDialogAccepted and hasCompletedProjectOnboarding so interactive
    claude sessions don't prompt the user for trust on startup.

    ``disabled_mcp`` (when not None) overwrites ``projects[cwd].disabledMcpServers``,
    the CLI's per-project MCP off-list; None leaves any existing value alone.
    """
    claude_json_path = paths.account_cfg_dir(name) / CLAUDE_JSON_NAME
    data: dict = read_json(claude_json_path) if claude_json_path.exists() else {}
    abs_cwd = os.path.abspath(cwd)
    projects: dict = data.setdefault("projects", {})
    existing_entry: dict = projects.get(abs_cwd, {})
    projects[abs_cwd] = {
        **existing_entry,
        "hasTrustDialogAccepted": True,
        "hasCompletedProjectOnboarding": True,
        "allowedTools": existing_entry.get("allowedTools", []),
    }
    if disabled_mcp is not None:
        projects[abs_cwd]["disabledMcpServers"] = list(disabled_mcp)
    write_json_secure(claude_json_path, data)


def _dir_mcp_oauth(cred_path: Path) -> dict:
    """The ``mcpOAuth`` a cfg dir's .credentials.json holds now; ``{}`` if absent/unreadable
    (compose rewrites the file anyway, so a torn one must not block a launch)."""
    try:
        mcp = read_json(cred_path).get("mcpOAuth") if cred_path.is_file() else None
    except (OSError, ValueError, AttributeError):
        return {}
    return mcp if isinstance(mcp, dict) else {}


def compose(name: str) -> Path:
    """Reconcile links and write the composed .credentials.json + .claude.json.

    Returns the config dir path (set CLAUDE_CONFIG_DIR to this when launching claude).
    
    For copilot accounts, skips writing .credentials.json since the proxy handles auth
    via environment variables (ANTHROPIC_BASE_URL + ANTHROPIC_AUTH_TOKEN).
    """
    from . import accounts
    
    reconcile_links(name)
    cfg_dir = paths.account_cfg_dir(name)

    # Copilot accounts don't use OAuth credentials — the proxy injects auth via env vars.
    # Only write .credentials.json for Anthropic accounts.
    if accounts.provider_or_none(name) != "copilot":
        # read_credentials decrypts the refreshToken in memory so the composed file
        # that claude reads is always plaintext — we must never write ciphertext there.
        # A worker holds no slot and no refresh token (#2629): the launch env carries the
        # envelope token (the only credential its sessions get) and a composed claudeAiOauth
        # blob would only be ignored — or rotated. It never reads a slot, envelope or not.
        claude_oauth = ({} if fleet_role.is_worker()
                        else read_credentials(paths.slot_path(name)))
        # MCP OAuth: the same capture + publish as sync_cfg_mcp_oauth (spec 2026-10-13).
        # Capture first, so a bundle a CLI rotated in this dir is never rolled back; then
        # publish the store's public view, so a dir never holds an MCP refresh token and a
        # cleared bundle is not resurrected.
        cred_path = cfg_dir / CREDENTIALS_NAME
        dir_mcp = _dir_mcp_oauth(cred_path)
        # A worker publishes the pushed view, purges the keys pushed with it, and keeps a
        # login the view has not caught up with (#3287).
        drop = pushed_drop_keys()
        capture_cfg_mcp(dir_mcp, drop=drop)
        mcp = publish_mcp(dir_mcp, publishable_store(dir_mcp, read_shared_mcp(), drop=drop), drop=drop)
        write_json_secure(cred_path, compose_credentials(claude_oauth, mcp))

    # Write .claude.json (real file, never a symlink)
    write_json_secure(cfg_dir / CLAUDE_JSON_NAME, compose_claude_json(name))

    prune_backups(cfg_dir)

    return cfg_dir


def count_recent_corruptions(name: str, window_s: float = 3600.0) -> int:
    """How many ``.claude.json.corrupted.*`` artifacts *name*'s cfg dir gained recently.

    Each one is a distinct event where some host's Claude Code failed to parse the shared
    config and reset it to defaults (#1005). Counted from mtime, so it survives across
    processes without extra bookkeeping. Fail-open: 0 on any error.

    Not host-attributed — the store is shared, so every host's artifacts land in the same
    directory. ``server.sessions.scratch_config.recent_torn_reads`` is the per-host signal;
    this is the fleet-wide one, and the gap between them is corruption seen by spawns that
    still read the account dir directly (live sessions).
    """
    now = time.time()
    try:
        backups = paths.account_cfg_dir(name) / "backups"
        return sum(
            1 for entry in backups.iterdir()
            if entry.name.startswith(f"{CLAUDE_JSON_NAME}.corrupted.")
            and now - entry.stat().st_mtime <= window_s
        )
    except (OSError, ValueError):
        return 0


def prune_backups(cfg_dir: Path, retain_s: float | None = None) -> None:
    """Age out claude's ``backups/`` recovery artifacts, keeping recent ones as evidence.

    ``backups/`` is where Claude Code parks a config it could not parse
    (``.claude.json.corrupted.<ts>``) plus a pre-write ``.claude.json.backup.<ts>``. compose()
    used to rmtree the whole directory on every call, on the theory that it was fallout from
    an unstable compose. #1005 showed otherwise: the artifacts are the ONLY on-disk record of
    a host reading a torn view of the shared ``.claude.json`` and resetting it to defaults —
    and compose() ran often enough to destroy each one within seconds of its creation, which
    is why ~1,100 resets/day went unnoticed for three days. Keep a retention window
    (``VIBERPIT_CONFIG_BACKUP_RETENTION_S``, default 24h) so a sample survives long enough for
    ``count_recent_corruptions`` and the watchdog to see it, and drop only what has aged out
    so the directory still cannot grow without bound.

    Best-effort and race-tolerant: the cfg dir can be a shared (sshfs) mount whose backups/ is
    concurrently rewritten by live claude processes on other hosts, so an entry can vanish
    between readdir and unlink. A vanished entry is the desired end-state — ignore it. Letting
    this cleanup raise strands EVERY driver launch / resume / titling pass on the mounted host
    (the "session stuck, re-send does nothing" incident, #895). We do NOT extend that swallow
    to reconcile_links(): those unlinks manage ViberPit's own symlinks and must still surface.
    """
    if retain_s is None:
        try:
            retain_s = float(os.environ.get("VIBERPIT_CONFIG_BACKUP_RETENTION_S", "86400"))
        except ValueError:
            retain_s = 86400.0
    backups = cfg_dir / "backups"
    try:
        if backups.is_symlink():
            # A symlink here is not claude's doing; it would redirect writes out of the cfg
            # dir. Remove it (never follow it into an rmtree) and let claude recreate a dir.
            backups.unlink()
            return
        if not backups.is_dir():
            return
        cutoff = time.time() - retain_s
        for entry in backups.iterdir():
            try:
                if entry.stat().st_mtime >= cutoff:
                    continue  # still inside the evidence window
                if entry.is_dir() and not entry.is_symlink():
                    shutil.rmtree(entry, ignore_errors=True)
                else:
                    entry.unlink()
            except OSError:
                continue  # a concurrent writer got there first — that is the end-state
    except OSError:
        # Includes the sshfs failure modes (ENOENT mid-readdir, EIO on a flapping mount).
        # Widened from the original FileNotFoundError deliberately: NOTHING about pruning a
        # throwaway artifact directory is worth stranding every launch/resume on this host.
        pass
