"""Tests for per-session git worktrees (the worktrees module)."""
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

from viberpit import brand, worktrees


def _git(*args: str, cwd: str) -> None:
    subprocess.run(["git", "-C", cwd, *args], check=True, capture_output=True)


def _make_repo(path: Path, branch: str = "main") -> None:
    subprocess.run(["git", "init", str(path), "-b", branch], check=True, capture_output=True)
    _git("config", "user.email", "t@example.com", cwd=str(path))
    _git("config", "user.name", "Test", cwd=str(path))
    (path / "README.md").write_text("hello\n")
    _git("add", "-A", cwd=str(path))
    _git("commit", "-m", "init", cwd=str(path))


def _rev(path: Path, ref: str) -> str:
    return subprocess.run(
        ["git", "-C", str(path), "rev-parse", ref],
        check=True, capture_output=True, text=True,
    ).stdout.strip()


def _make_repo_with_origin(local: Path, root: Path, branch: str = "main") -> tuple[str, str]:
    """Local repo whose `origin` is one commit AHEAD of local `branch`.

    Returns (local_sha, origin_sha): local tip (A) vs origin tip (B), B != A.
    """
    origin = root / "origin.git"
    subprocess.run(["git", "init", "--bare", str(origin), "-b", branch],
                   check=True, capture_output=True)
    _make_repo(local, branch)                                  # commit A
    _git("remote", "add", "origin", str(origin), cwd=str(local))
    _git("push", "-u", "origin", branch, cwd=str(local))       # origin @ A
    (local / "ahead.txt").write_text("remote is ahead\n")
    _git("add", "-A", cwd=str(local))
    _git("commit", "-m", "B (remote-only)", cwd=str(local))    # commit B
    origin_sha = _rev(local, "HEAD")
    _git("push", "origin", branch, cwd=str(local))             # origin @ B
    _git("reset", "--hard", "HEAD~1", cwd=str(local))          # local back to A
    _git("remote", "set-head", "origin", "--auto", cwd=str(local))
    return _rev(local, "HEAD"), origin_sha


class WorktreeTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)            # acts as repo_root
        self.repo = self.root / "myrepo"
        _make_repo(self.repo, branch="main")
        # a second branch that is NOT checked out anywhere
        _git("branch", "feature", cwd=str(self.repo))

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_no_branch_creates_detached_worktree(self) -> None:
        """branch=None → a detached per-session worktree (its own dir), so repo
        sessions without a selected branch still get isolated working directories."""
        info = worktrees.create_worktree(str(self.repo), None, "no00branch-2222", str(self.root))
        self.assertIsNone(info.branch)
        self.assertFalse(info.is_child)
        self.assertTrue(os.path.isdir(info.path))
        self.assertTrue(worktrees.is_managed_path(info.path, str(self.root)))
        # The worktree is on a DETACHED HEAD (symbolic-ref fails when detached).
        sym = subprocess.run(
            ["git", "-C", info.path, "symbolic-ref", "-q", "HEAD"],
            capture_output=True, text=True,
        )
        self.assertNotEqual(sym.returncode, 0, "expected a detached HEAD in the worktree")

    def test_two_detached_worktrees_are_distinct(self) -> None:
        a = worktrees.create_worktree(str(self.repo), None, "aaaaaaaa-0001", str(self.root))
        b = worktrees.create_worktree(str(self.repo), None, "bbbbbbbb-0002", str(self.root))
        self.assertNotEqual(a.path, b.path)
        self.assertTrue(os.path.isdir(a.path) and os.path.isdir(b.path))

    def test_checks_out_selected_branch_directly(self) -> None:
        info = worktrees.create_worktree(str(self.repo), "feature", "abc12345-0000", str(self.root))
        self.assertFalse(info.is_child)
        self.assertEqual(info.branch, "feature")
        self.assertTrue(os.path.isdir(info.path))
        # the worktree is actually on `feature`
        head = subprocess.run(
            ["git", "-C", info.path, "rev-parse", "--abbrev-ref", "HEAD"],
            capture_output=True, text=True,
        ).stdout.strip()
        self.assertEqual(head, "feature")
        # and it lives under <root>/.ccswitch/worktrees/
        self.assertTrue(worktrees.is_managed_path(info.path, str(self.root)))

    def test_real_checkout_is_untouched(self) -> None:
        before = subprocess.run(
            ["git", "-C", str(self.repo), "rev-parse", "--abbrev-ref", "HEAD"],
            capture_output=True, text=True,
        ).stdout.strip()
        worktrees.create_worktree(str(self.repo), "feature", "abc12345-0000", str(self.root))
        after = subprocess.run(
            ["git", "-C", str(self.repo), "rev-parse", "--abbrev-ref", "HEAD"],
            capture_output=True, text=True,
        ).stdout.strip()
        self.assertEqual(before, after)  # still on main; never switched

    def test_busy_branch_falls_back_to_child(self) -> None:
        # `main` is checked out in the real repo, so it cannot be checked out again.
        info = worktrees.create_worktree(str(self.repo), "main", "def67890-1111", str(self.root))
        self.assertTrue(info.is_child)
        self.assertTrue(info.branch.startswith("viberpit/main-"))
        self.assertTrue(os.path.isdir(info.path))

    def _branch_exists(self, branch: str) -> bool:
        return worktrees.local_branch_exists(str(self.repo), branch)

    def test_remove_requires_an_ownership_predicate(self) -> None:
        """D-22: no default — a caller cannot skip the ownership question."""
        import inspect
        param = inspect.signature(worktrees.remove_worktree).parameters["owned_branch"]
        self.assertIs(param.kind, inspect.Parameter.KEYWORD_ONLY)
        self.assertIs(param.default, inspect.Parameter.empty)
        info = worktrees.create_worktree(str(self.repo), "main", "def67890-1111", str(self.root))
        with self.assertRaises(TypeError):
            worktrees.remove_worktree(info.path)  # type: ignore[call-arg]
        self.assertTrue(os.path.isdir(info.path))

    def test_an_unowned_session_shaped_branch_is_kept(self) -> None:
        """A name match is not proof: the predicate's no keeps even a viberpit/ branch."""
        info = worktrees.create_worktree(str(self.repo), "main", "def67890-1111", str(self.root))
        asked: list[str] = []
        self.assertTrue(worktrees.remove_worktree(
            info.path, owned_branch=lambda b: asked.append(b) or False))
        self.assertFalse(os.path.isdir(info.path))
        self.assertEqual(asked, [info.branch])
        self.assertTrue(self._branch_exists(info.branch))

    def test_an_owned_branch_is_deleted_whatever_its_name(self) -> None:
        info = worktrees.create_worktree(str(self.repo), "feature", "abc12345-0000",
                                         str(self.root))
        self.assertEqual(info.branch, "feature")
        self.assertTrue(worktrees.remove_worktree(info.path, owned_branch=lambda b: True))
        self.assertFalse(self._branch_exists("feature"))

    def test_branch_presence_tells_absent_from_unknown(self) -> None:
        self.assertIs(worktrees.branch_presence(str(self.repo), "feature"), True)
        self.assertIs(worktrees.branch_presence(str(self.repo), "nope"), False)
        not_a_repo = self.root / "plain"
        not_a_repo.mkdir()
        self.assertIsNone(worktrees.branch_presence(str(not_a_repo), "feature"))
        self.assertFalse(worktrees.local_branch_exists(str(not_a_repo), "feature"))

    def test_a_predicate_that_raises_keeps_the_branch(self) -> None:
        info = worktrees.create_worktree(str(self.repo), "main", "def67890-1111", str(self.root))

        def boom(_b: str) -> bool:
            raise RuntimeError("db down")
        self.assertTrue(worktrees.remove_worktree(info.path, owned_branch=boom))
        self.assertTrue(self._branch_exists(info.branch))

    def test_a_child_branch_takes_the_configured_prefix(self) -> None:
        info = worktrees.create_worktree(str(self.repo), "main", "def67890-1111",
                                         str(self.root), branch_prefix="agent/")
        self.assertTrue(info.is_child)
        self.assertEqual(info.branch, "agent/main-def67890")
        self.assertEqual(worktrees._child_branch("main", "def67890-1111", "agent/"),
                         info.branch)

    def test_remove_clean_worktree_and_child_branch(self) -> None:
        info = worktrees.create_worktree(str(self.repo), "main", "def67890-1111", str(self.root))
        self.assertTrue(worktrees.remove_worktree(info.path, owned_branch=brand.is_session_branch))
        self.assertFalse(os.path.isdir(info.path))
        # the per-session child branch was deleted too
        branches = subprocess.run(
            ["git", "-C", str(self.repo), "branch", "--format=%(refname:short)"],
            capture_output=True, text=True,
        ).stdout
        self.assertNotIn(info.branch, branches.split())

    def _branches(self) -> list[str]:
        return subprocess.run(
            ["git", "-C", str(self.repo), "branch", "--format=%(refname:short)"],
            capture_output=True, text=True,
        ).stdout.split()

    def test_remove_deletes_a_legacy_prefixed_child_branch(self) -> None:
        """#1369 — a worktree created BEFORE the rebrand is torn down by this code.

        Its branch is `ccswitch/<base>-<id>` and no longer matches the emitted
        prefix, so a single-spelling guard would silently stop tidying up: the
        worktree goes, the branch stays, forever and in every clone. Nothing else
        ever deletes it, which is why the accept side here is permanent.
        """
        info = worktrees.create_worktree(str(self.repo), "main", "def67890-1111", str(self.root))
        legacy = info.branch.replace("viberpit/", "ccswitch/", 1)
        _git("branch", "-m", info.branch, legacy, cwd=info.path)
        self.assertIn(legacy, self._branches())

        self.assertTrue(worktrees.remove_worktree(info.path, owned_branch=brand.is_session_branch))
        self.assertNotIn(legacy, self._branches())

    def test_remove_keeps_a_branch_that_is_not_ours(self) -> None:
        """The guard has to be able to REFUSE, or the test above proves nothing.

        A worktree sitting on a branch the user named is never deleted — the
        prefix is the whole licence to run `git branch -D`.
        """
        info = worktrees.create_worktree(str(self.repo), "main", "def67890-1111", str(self.root))
        _git("branch", "-m", info.branch, "my-own-work", cwd=info.path)

        self.assertTrue(worktrees.remove_worktree(info.path, owned_branch=brand.is_session_branch))
        self.assertIn("my-own-work", self._branches())

    def test_remove_ignores_leftover_codex_attachment_staging(self) -> None:
        """#1291 — a Codex session may leave workspace-local staged attachment
        copies behind (server/codex/driver.py:_stage_in_workspace). Untracked,
        they must not read as "dirty" and block the worktree's own removal."""
        # Both spellings (#1373): a worktree created before the rebrand keeps
        # staging under the legacy name for its whole life.
        for i, dirname in enumerate(brand.CODEX_ATTACHMENTS_DIRNAMES):
            with self.subTest(dirname=dirname):
                info = worktrees.create_worktree(
                    str(self.repo), "main", f"def6789{i}-1111", str(self.root))
                staging = Path(info.path) / dirname
                staging.mkdir()
                (staging / "deadbeef.png").write_bytes(b"staged")
                self.assertTrue(worktrees.remove_worktree(info.path, owned_branch=brand.is_session_branch))
                self.assertFalse(os.path.isdir(info.path))

    def test_remove_keeps_dirty_worktree(self) -> None:
        info = worktrees.create_worktree(str(self.repo), "feature", "abc12345-0000", str(self.root))
        (Path(info.path) / "scratch.txt").write_text("uncommitted work\n")
        self.assertFalse(worktrees.remove_worktree(info.path, owned_branch=brand.is_session_branch))  # left in place
        self.assertTrue(os.path.isdir(info.path))               # work preserved

    def test_non_git_dir_raises(self) -> None:
        plain = self.root / "plain"
        plain.mkdir()
        with self.assertRaises(worktrees.WorktreeError):
            worktrees.create_worktree(str(plain), "main", "x-1", str(self.root))

    def test_dash_branch_raises_worktree_error(self) -> None:
        """Branch names starting with '-' are rejected before any git call (arg-injection guard)."""
        with self.assertRaises(worktrees.WorktreeError) as ctx:
            worktrees.create_worktree(str(self.repo), "-evil", "abc12345-0000", str(self.root))
        self.assertIn("invalid branch name", str(ctx.exception))

    def test_nonexistent_branch_raises_unresolvable(self) -> None:
        """A branch that resolves to no ref at all (deleted on merge between
        enqueue and spawn — issue #836) raises the distinct
        BranchRefUnresolvableError so the orchestrator can treat the race as
        benign. Still a WorktreeError subclass for existing catch-sites."""
        with self.assertRaises(worktrees.BranchRefUnresolvableError) as ctx:
            worktrees.create_worktree(
                str(self.repo), "gone-on-merge", "abc12345-0000", str(self.root))
        self.assertIsInstance(ctx.exception, worktrees.WorktreeError)
        self.assertIn("invalid reference", str(ctx.exception))


class WorktreeLockingTests(unittest.TestCase):
    """Regression tests for #177 — a sibling session's cleanup must never reap a
    live session's worktree admin record.

    Two mechanisms are exercised: (1) every session worktree is `git worktree
    lock`'d on create, so a global `git worktree prune` skips it; (2) create-time
    cleanup is scoped to the session's own `dest`, so it never touches a sibling.
    """

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.repo = self.root / "myrepo"
        _make_repo(self.repo, branch="main")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _porcelain(self) -> str:
        return subprocess.run(
            ["git", "-C", str(self.repo), "worktree", "list", "--porcelain"],
            capture_output=True, text=True,
        ).stdout

    def _is_registered(self, path: str) -> bool:
        target = os.path.abspath(path)
        for line in self._porcelain().splitlines():
            if line.startswith("worktree "):
                if os.path.abspath(line[len("worktree "):].strip()) == target:
                    return True
        return False

    def test_created_worktree_is_locked(self) -> None:
        """Item 1: a freshly-created session worktree is locked so prune skips it."""
        info = worktrees.create_worktree(str(self.repo), None, "aaaaaaaa-0001", str(self.root))
        r = subprocess.run(
            ["git", "-C", info.path, "worktree", "list", "--porcelain"],
            capture_output=True, text=True,
        ).stdout
        # The block for our dest carries a `locked` marker.
        self.assertIn("locked", r, "expected the session worktree to be git-locked")

    def test_locked_worktree_survives_prune_after_dir_loss(self) -> None:
        """The exact #177 reap: a worktree whose dir vanished (SIGKILL'd restart)
        is normally prunable, but locking makes `git worktree prune` skip it."""
        info = worktrees.create_worktree(str(self.repo), None, "aaaaaaaa-0001", str(self.root))
        # Simulate the crash: the working dir is gone but the admin record remains.
        subprocess.run(["rm", "-rf", info.path], check=True)
        subprocess.run(["git", "-C", str(self.repo), "worktree", "prune"], check=True)
        self.assertTrue(
            self._is_registered(info.path),
            "a locked worktree must survive a global prune even with its dir deleted",
        )

    def test_creating_sibling_does_not_reap_live_worktree(self) -> None:
        """End-to-end #177: session A is live; creating session B must not drop A's
        admin registration (old code's global prune reaped a prunable A)."""
        a = worktrees.create_worktree(str(self.repo), None, "aaaaaaaa-0001", str(self.root))
        # Put A into the prunable state the SIGKILL'd restart produced.
        subprocess.run(["rm", "-rf", a.path], check=True)
        # A sibling session starts — its create must not touch A.
        worktrees.create_worktree(str(self.repo), None, "bbbbbbbb-0002", str(self.root))
        self.assertTrue(
            self._is_registered(a.path),
            "creating a sibling session reaped a live session's worktree (#177)",
        )

    def test_reuses_stale_dest_path(self) -> None:
        """Item 2: scoped cleanup clears a stale (locked, dir-gone) record at the
        session's OWN dest so the same short-session id can be reused."""
        a = worktrees.create_worktree(str(self.repo), None, "aaaaaaaa-0001", str(self.root))
        dest = a.path
        subprocess.run(["rm", "-rf", dest], check=True)   # stale locked record at dest
        # Same session id → same dest path; create must clear the stale record and succeed.
        b = worktrees.create_worktree(str(self.repo), None, "aaaaaaaa-0001", str(self.root))
        self.assertEqual(os.path.abspath(b.path), os.path.abspath(dest))
        self.assertTrue(os.path.isdir(b.path))

    def test_remove_unlocks_and_removes_locked_worktree(self) -> None:
        """Teardown must unlock the (now-locked) worktree before removing it."""
        info = worktrees.create_worktree(str(self.repo), "main", "def67890-1111", str(self.root))
        self.assertTrue(worktrees.remove_worktree(info.path, owned_branch=brand.is_session_branch))
        self.assertFalse(os.path.isdir(info.path))
        self.assertFalse(self._is_registered(info.path))


def _cfg(cwd: str, key: str) -> str:
    return subprocess.run(["git", "-C", cwd, "config", "--get", key],
                          capture_output=True, text=True).stdout.strip()


class WorktreeConfigIsolationTests(unittest.TestCase):
    """#2935 — all worktrees of a clone share ONE ``.git/config``, so a hooks
    install (``git config core.hooksPath …``) in one session used to swap the
    hooks of every sibling session, mid-commit included."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.repo = self.root / "myrepo"
        _make_repo(self.repo, branch="main")
        self.default_hooks = str(self.repo / ".git" / "hooks")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _pair(self) -> tuple[str, str]:
        a = worktrees.create_worktree(str(self.repo), None, "aaaaaaaa-0001", str(self.root))
        b = worktrees.create_worktree(str(self.repo), None, "bbbbbbbb-0002", str(self.root))
        return a.path, b.path

    def test_shared_hooks_path_write_in_one_worktree_does_not_reach_a_sibling(self) -> None:
        a, b = self._pair()
        _git("config", "core.hooksPath", ".husky/_", cwd=a)   # what husky runs
        self.assertEqual(_cfg(b, "core.hooksPath"), self.default_hooks)

    def test_per_worktree_hooks_path_change_stays_in_that_worktree(self) -> None:
        a, b = self._pair()
        _git("config", "--worktree", "core.hooksPath", ".husky/_", cwd=a)
        self.assertEqual(_cfg(a, "core.hooksPath"), ".husky/_")
        self.assertEqual(_cfg(b, "core.hooksPath"), self.default_hooks)
        self.assertEqual(_cfg(str(self.repo), "core.hooksPath"), "")

    def test_hooks_install_in_one_session_does_not_run_in_another_sessions_commit(self) -> None:
        a, b = self._pair()
        hooks = Path(a) / "evil-hooks"
        hooks.mkdir()
        pre = hooks / "pre-commit"
        pre.write_text("#!/bin/sh\nexit 1\n")
        pre.chmod(0o755)
        _git("config", "core.hooksPath", str(hooks), cwd=a)
        _git("config", "user.email", "t@example.com", cwd=b)
        _git("config", "user.name", "Test", cwd=b)
        (Path(b) / "x.txt").write_text("x\n")
        _git("add", "x.txt", cwd=b)
        _git("commit", "-m", "unaffected", cwd=b)   # check=True: raises if the hook ran

    def test_existing_shared_value_is_pinned_as_it_stood(self) -> None:
        _git("config", "core.hooksPath", ".githooks", cwd=str(self.repo))
        a, _ = self._pair()
        _git("config", "core.hooksPath", ".husky/_", cwd=str(self.repo))
        self.assertEqual(_cfg(a, "core.hooksPath"), ".githooks")

    def test_relock_keeps_a_sessions_own_per_worktree_choice(self) -> None:
        a, _ = self._pair()
        _git("config", "--worktree", "core.hooksPath", ".husky/_", cwd=a)
        worktrees.lock_worktree(str(self.repo), Path(a))   # recovery re-lock path
        self.assertEqual(_cfg(a, "core.hooksPath"), ".husky/_")

    def test_core_worktree_in_shared_config_skips_isolation(self) -> None:
        _git("config", "core.worktree", str(self.repo), cwd=str(self.repo))
        a = worktrees.create_worktree(str(self.repo), None, "aaaaaaaa-0001", str(self.root))
        self.assertTrue(os.path.isdir(a.path))
        self.assertEqual(_cfg(str(self.repo), "extensions.worktreeConfig"), "")


class WorktreeFreshFromOriginTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.repo = self.root / "myrepo"
        self.local_sha, self.origin_sha = _make_repo_with_origin(self.repo, self.root)
        self.assertNotEqual(self.local_sha, self.origin_sha)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_no_branch_uses_remote_default_tip(self) -> None:
        """branch=None with origin → detached at origin/HEAD tip, not local HEAD."""
        info = worktrees.create_worktree(str(self.repo), None, "bbbbbbbb-0002", str(self.root))
        self.assertIsNone(info.branch)
        self.assertFalse(info.is_child)
        self.assertEqual(_rev(Path(info.path), "HEAD"), self.origin_sha)
        self.assertNotEqual(_rev(Path(info.path), "HEAD"), self.local_sha)

    def test_remote_branch_is_fresh_child(self) -> None:
        """branch on origin → isolated child branch based at origin/<branch> tip."""
        info = worktrees.create_worktree(str(self.repo), "main", "cccccccc-0003", str(self.root))
        self.assertTrue(info.is_child)
        self.assertTrue(info.branch.startswith("viberpit/main-"))
        self.assertEqual(_rev(Path(info.path), "HEAD"), self.origin_sha)

    def test_user_local_refs_unchanged(self) -> None:
        """Creating a session never moves the user's local branch or tracking refs."""
        worktrees.create_worktree(str(self.repo), "main", "dddddddd-0004", str(self.root))
        self.assertEqual(_rev(self.repo, "main"), self.local_sha)
        self.assertEqual(_rev(self.repo, "refs/remotes/origin/main"), self.origin_sha)

    def test_fetch_failure_falls_back_to_local(self) -> None:
        """A configured-but-unreachable origin does NOT abort the session: fetch is
        best-effort, so we fall back to a local-ref worktree and log a warning.

        Many real origins are not fetchable non-interactively (private repos, no
        cached credentials, the credential-less deploy box, offline) — refusing to
        start a session in those cases would be far worse than a slightly-stale base.
        """
        _git("remote", "set-url", "origin", str(self.root / "does-not-exist.git"),
             cwd=str(self.repo))
        with self.assertLogs("viberpit.worktrees", level="WARNING") as cm:
            info = worktrees.create_worktree(str(self.repo), "main", "aaaaaaaa-0001", str(self.root))
        # Session started, based on the LOCAL ref (origin tip was never reachable).
        self.assertEqual(_rev(Path(info.path), "HEAD"), self.local_sha)
        self.assertNotEqual(_rev(Path(info.path), "HEAD"), self.origin_sha)
        # The operator is warned that the base could not be refreshed from origin.
        self.assertTrue(any("fetch" in line.lower() for line in cm.output))

    def test_local_only_branch_uses_local_base(self) -> None:
        """A branch that exists only locally (not on origin) is based off the local
        ref even though origin is configured — there is no remote tip to be fresh against."""
        _git("branch", "localfeature", cwd=str(self.repo))   # at local A, never pushed
        info = worktrees.create_worktree(str(self.repo), "localfeature", "eeeeeeee-0005", str(self.root))
        self.assertFalse(info.is_child)
        self.assertEqual(info.branch, "localfeature")
        self.assertEqual(_rev(Path(info.path), "HEAD"), self.local_sha)


class WorktreeConcurrencyTests(unittest.TestCase):
    """Concurrent create_worktree against ONE clone must not race on git's
    shared lockfiles. `worktree add -b <child> ... origin/<branch>` writes
    upstream-tracking keys into the clone's `.git/config`, guarded by
    `.git/config.lock`; git fails immediately (does NOT wait) when the lock is
    held, so without per-clone serialization a burst of spawns loses all-but-one
    to `could not lock config file .git/config: File exists` (pr-doctor
    multi-trigger spawn_failed, 2026-08-17)."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.repo = self.root / "myrepo"
        _make_repo_with_origin(self.repo, self.root)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_concurrent_child_creations_all_succeed(self) -> None:
        """N threads each creating a fresh child off origin/main must all get a
        distinct worktree — none lost to a config.lock collision."""
        import concurrent.futures

        n = 8

        def make(i: int) -> worktrees.WorktreeInfo:
            # Distinct session id per call → distinct viberpit/main-<short> child
            # branch, but ALL write upstream config into the one shared clone.
            return worktrees.create_worktree(
                str(self.repo), "main", f"conc{i:04d}-{i:04d}", str(self.root))

        with concurrent.futures.ThreadPoolExecutor(max_workers=n) as ex:
            infos = list(ex.map(make, range(n)))

        # Every call produced a usable child worktree on a unique path/branch.
        self.assertEqual(len(infos), n)
        self.assertTrue(all(info.is_child for info in infos))
        self.assertEqual(len({info.path for info in infos}), n)
        self.assertEqual(len({info.branch for info in infos}), n)
        for info in infos:
            self.assertTrue(os.path.isdir(info.path))


class CurrentBranchTests(unittest.TestCase):
    """worktrees.current_branch — read the branch checked out at a path (PR-join backfill)."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_returns_checked_out_branch(self) -> None:
        repo = self.root / "repo"
        _make_repo(repo, branch="feat/x")
        self.assertEqual(worktrees.current_branch(str(repo)), "feat/x")

    def test_returns_none_for_detached_head(self) -> None:
        repo = self.root / "repo"
        _make_repo(repo, branch="main")
        _git("checkout", _rev(repo, "HEAD"), cwd=str(repo))   # detach
        self.assertIsNone(worktrees.current_branch(str(repo)))

    def test_returns_none_for_non_repo(self) -> None:
        plain = self.root / "plain"
        plain.mkdir()
        self.assertIsNone(worktrees.current_branch(str(plain)))


class AuthoredBranchesTests(unittest.TestCase):
    """worktrees.authored_branches — feature branches from reflog + current branch."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_remote_refs_from_reflog_are_excluded(self) -> None:
        # `git checkout origin/main` writes "checkout: moving from … to origin/main"
        # into the reflog; a PR headRefName never carries the remote prefix, so
        # remote-tracking names must not leak into authored_branches (they bloat
        # the PR poller's GraphQL pair list — observed as origin/* DB pollution).
        repo = self.root / "repo"
        _make_repo(repo, branch="main")
        _git("update-ref", "refs/remotes/origin/main", "HEAD", cwd=str(repo))
        _git("checkout", "--detach", "origin/main", cwd=str(repo))
        _git("checkout", "-b", "feat/x", cwd=str(repo))
        self.assertEqual(worktrees.authored_branches(str(repo)), ["feat/x"])

    def test_is_remote_ref(self) -> None:
        self.assertTrue(worktrees.is_remote_ref("origin/main"))
        self.assertTrue(worktrees.is_remote_ref("remotes/origin/feat/x"))
        self.assertFalse(worktrees.is_remote_ref("feat/origin-fix"))
        self.assertFalse(worktrees.is_remote_ref("main"))


class DiskHeadroomTests(unittest.TestCase):
    """Tests for check_disk_headroom preflight and DiskSpaceError."""

    class _FakeStatvfs:
        """Shape-compatible with os.statvfs_result for the fields we read."""
        def __init__(self, *, frsize=4096, bavail=10_000_000, files=1_000_000, favail=500_000):
            self.f_frsize = frsize
            self.f_bavail = bavail
            self.f_files = files
            self.f_favail = favail

    def test_headroom_ok_no_raise(self) -> None:
        """Default headroom (2 GiB bytes, 100k inodes) with plenty available."""
        original_statvfs = os.statvfs
        try:
            os.statvfs = lambda p: self._FakeStatvfs()
            worktrees.check_disk_headroom("/tmp")  # ~40 GB / 500k inodes free — fine
        finally:
            os.statvfs = original_statvfs

    def test_headroom_low_bytes_raises(self) -> None:
        """Insufficient bytes → DiskSpaceError."""
        original_statvfs = os.statvfs
        try:
            os.statvfs = lambda p: self._FakeStatvfs(bavail=100)  # ~400 KB free
            with self.assertRaises(worktrees.DiskSpaceError) as ctx:
                worktrees.check_disk_headroom("/tmp")
            self.assertIn("insufficient disk headroom", str(ctx.exception))
        finally:
            os.statvfs = original_statvfs

    def test_headroom_low_inodes_raises(self) -> None:
        """Insufficient inodes → DiskSpaceError."""
        original_statvfs = os.statvfs
        try:
            os.statvfs = lambda p: self._FakeStatvfs(favail=500)
            with self.assertRaises(worktrees.DiskSpaceError) as ctx:
                worktrees.check_disk_headroom("/tmp")
            self.assertIn("inode", str(ctx.exception))
        finally:
            os.statvfs = original_statvfs

    def test_headroom_inode_check_skipped_when_fs_reports_none(self) -> None:
        """btrfs-style: f_files == 0 means no inode accounting — must not raise."""
        original_statvfs = os.statvfs
        try:
            os.statvfs = lambda p: self._FakeStatvfs(files=0, favail=0)
            worktrees.check_disk_headroom("/tmp")
        finally:
            os.statvfs = original_statvfs

    def test_headroom_env_overrides(self) -> None:
        """VIBERPIT_MIN_FREE_BYTES env var overrides default threshold."""
        original_statvfs = os.statvfs
        original_env = os.environ.copy()
        try:
            os.statvfs = lambda p: self._FakeStatvfs(bavail=10_000_000)
            os.environ["VIBERPIT_MIN_FREE_BYTES"] = str(10_000_000 * 4096 + 1)
            with self.assertRaises(worktrees.DiskSpaceError):
                worktrees.check_disk_headroom("/tmp")
        finally:
            os.statvfs = original_statvfs
            os.environ.clear()
            os.environ.update(original_env)

    def test_disk_space_error_is_worktree_error(self) -> None:
        """DiskSpaceError is a WorktreeError so existing catch-sites work."""
        self.assertTrue(issubclass(worktrees.DiskSpaceError, worktrees.WorktreeError))
        self.assertIn("insufficient disk headroom", worktrees.DISK_EXHAUSTION_MARKERS)

    def test_create_worktree_preflights_before_git(self) -> None:
        """When headroom is too low, create_worktree raises DiskSpaceError WITHOUT
        running any git subprocess (fail-fast: no churn on a full disk)."""
        tmp = tempfile.TemporaryDirectory()
        try:
            tmp_path = Path(tmp.name)
            # Create a real repo for rev-parse to work on
            subprocess.run(["git", "init", "-q", str(tmp_path / "repo")], check=True)

            original_statvfs = os.statvfs
            calls: list[list[str]] = []

            def _no_git(args):
                calls.append(args)
                raise AssertionError(f"git must not run when disk is exhausted: {args}")

            # rev-parse runs BEFORE the preflight (cheap, read-only) — allow only that.
            real_run = worktrees._run

            def _guarded(args):
                if "rev-parse" in args:
                    return real_run(args)
                return _no_git(args)

            try:
                os.statvfs = lambda p: self._FakeStatvfs(favail=10)
                worktrees._run = _guarded
                with self.assertRaises(worktrees.DiskSpaceError):
                    worktrees.create_worktree(
                        str(tmp_path / "repo"), None, "sess1234", str(tmp_path / "root")
                    )
            finally:
                os.statvfs = original_statvfs
                worktrees._run = real_run
        finally:
            tmp.cleanup()


if __name__ == "__main__":
    unittest.main()


class WorktreeFetchCredentialsTests(unittest.TestCase):
    """The worktree base fetch must use the same App credential as ensure_clone.

    Same anti-pattern as gitrepos._run_git before issue #887: a NETWORK git call
    through a bare subprocess.run, silently unauthenticated for a private repo.
    Its own docstring used to accept that ("private repos with no cached
    credentials") — that is the bug, not a fact of life.
    """

    def setUp(self) -> None:
        from viberpit import gitrepos
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.repo = Path(self._tmp.name) / "clone"
        subprocess.run(["git", "init", str(self.repo)], check=True, capture_output=True)
        subprocess.run(
            ["git", "-C", str(self.repo), "remote", "add", "origin",
             "https://github.com/cairnea/KinDash.git"],
            check=True, capture_output=True)
        self.addCleanup(gitrepos.set_token_provider, None)

    def test_fetch_carries_the_app_credential_env(self) -> None:
        from unittest import mock
        from viberpit import gitrepos
        gitrepos.set_token_provider(lambda owner: "ghs_wt")
        seen: dict = {}

        real = subprocess.run

        def spy(args, **kw):
            if "fetch" in args:
                seen.update(kw.get("env") or {})
                return subprocess.CompletedProcess(args, 0, stdout="", stderr="")
            return real(args, **kw)

        with mock.patch.object(worktrees.subprocess, "run", spy):
            worktrees._try_fetch_origin(str(self.repo))

        self.assertEqual(seen.get("VIBERPIT_GIT_TOKEN"), "ghs_wt")

    def test_fetch_without_a_provider_inherits_ambient_env(self) -> None:
        from unittest import mock
        from viberpit import gitrepos
        gitrepos.set_token_provider(None)
        seen: list = []

        real = subprocess.run

        def spy(args, **kw):
            if "fetch" in args:
                seen.append(kw.get("env"))
                return subprocess.CompletedProcess(args, 0, stdout="", stderr="")
            return real(args, **kw)

        with mock.patch.object(worktrees.subprocess, "run", spy):
            worktrees._try_fetch_origin(str(self.repo))

        self.assertEqual(seen, [None])


class BranchPrefixTests(unittest.TestCase):
    """The per-session branch prefix: one emitted spelling, both spellings matched.

    Phase 2c of the rebrand (#1369). These live here rather than in
    `tests/test_brand.py` because `worktrees` is the only consumer — the prefix
    exists to license a `git branch -D`, and the end-to-end proof of that is the
    remove_worktree cases above.
    """

    def test_emitted_prefix_derives_from_the_slug(self) -> None:
        self.assertEqual(brand.BRANCH_PREFIX, f"{brand.SLUG}/")
        self.assertEqual(brand.LEGACY_BRANCH_PREFIX, f"{brand.LEGACY_SLUG}/")
        # Emitted first: a caller that wants "the" prefix reads [0].
        self.assertEqual(brand.BRANCH_PREFIXES[0], brand.BRANCH_PREFIX)

    def test_child_branch_is_emitted_in_one_spelling(self) -> None:
        """Hand-typed on purpose: deriving it from BRANCH_PREFIX asserts nothing."""
        self.assertEqual(worktrees._child_branch("main", "def67890-1111"),
                         "viberpit/main-def67890")

    def test_both_spellings_are_recognised(self) -> None:
        for branch in ("viberpit/main-abcd", "ccswitch/main-abcd"):
            self.assertTrue(brand.is_session_branch(branch), branch)

    def test_a_branch_that_is_not_ours_is_rejected(self) -> None:
        # `git branch -D` runs on this answer, so the false cases matter more than
        # the true ones. `viberpit-ui` in particular must NOT match: it shares the
        # stem, but the separator is what tells a session branch from a user's.
        for branch in ("main", "feature/login", "viberpit-ui",
                       "pm/feature-map-viberpit", "", "not-viberpit/x"):
            self.assertFalse(brand.is_session_branch(branch), branch)

    def test_a_non_string_is_rejected_rather_than_raising(self) -> None:
        # rev-parse can fail and remove_worktree passes "" through; a TypeError here
        # would abort a teardown that has already removed the worktree.
        self.assertFalse(brand.is_session_branch(None))  # type: ignore[arg-type]


class CommitsAheadOfDefaultTests(unittest.TestCase):
    """``commits_ahead_of_default`` is the completion bar's evidence for a no-PR
    claim (``PrFacts.commits_ahead``): 0 = nothing a PR could carry."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.local = self.root / "local"
        _make_repo_with_origin(self.local, self.root)
        _git("reset", "--hard", "origin/main", cwd=str(self.local))

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_a_branch_at_the_base_has_nothing_ahead(self) -> None:
        _git("checkout", "-b", "fix/x", cwd=str(self.local))
        self.assertEqual(worktrees.commits_ahead_of_default(str(self.local)), 0)

    def test_new_commits_are_counted(self) -> None:
        _git("checkout", "-b", "fix/x", cwd=str(self.local))
        for name in ("a.txt", "b.txt"):
            (self.local / name).write_text(name)
            _git("add", "-A", cwd=str(self.local))
            _git("commit", "-m", name, cwd=str(self.local))
        self.assertEqual(worktrees.commits_ahead_of_default(str(self.local)), 2)

    def test_no_recorded_origin_head_is_unknown(self) -> None:
        _git("remote", "set-head", "origin", "--delete", cwd=str(self.local))
        self.assertIsNone(worktrees.commits_ahead_of_default(str(self.local)))

    def test_a_non_git_dir_is_unknown(self) -> None:
        self.assertIsNone(worktrees.commits_ahead_of_default(str(self.root)))


def test_verified_created_worktree_requires_repository_branch_and_creation_time(tmp_path):
    import time
    repo, other, extra = tmp_path / "repo", tmp_path / "other", tmp_path / "extra"
    _make_repo(repo)
    _make_repo(other)
    start = time.time() * 1000
    _git("worktree", "add", "-b", "fix/extra", str(extra), cwd=str(repo))
    end = time.time() * 1000
    assert worktrees.verified_created_worktree_branch(str(repo), str(extra), "fix/extra", start, end) == "fix/extra"
    assert worktrees.verified_created_worktree_branch(str(other), str(extra), "fix/extra", start, end) is None
    assert worktrees.verified_created_worktree_branch(str(repo), str(extra), "fix/wrong", start, end) is None
    assert worktrees.verified_created_worktree_branch(str(repo), str(extra), "fix/extra", start + 60000, end + 60000) is None
    assert worktrees.verified_created_worktree_branch(str(repo), str(extra), "fix/extra", None, end) is None
    assert worktrees.verified_created_worktree_branch(str(repo), str(tmp_path / "missing"), "fix/extra", start, end) is None


def test_push_evidence_reports_the_upstream_branch_not_the_local_name(tmp_path):
    """#2909: a worktree on `viberpit/fix-abc` that pushed to `fix/x` links by the
    branch it actually pushed to, plus its HEAD sha."""
    local = tmp_path / "local"
    _make_repo_with_origin(local, tmp_path)
    _git("checkout", "-b", "viberpit/fix-abc", cwd=str(local))
    (local / "f.txt").write_text("f\n")
    _git("add", "-A", cwd=str(local))
    _git("commit", "-m", "f", cwd=str(local))
    _git("push", "-u", "origin", "HEAD:fix/x", cwd=str(local))
    assert worktrees.push_evidence(str(local)) == ("fix/x", _rev(local, "HEAD"))


def test_push_evidence_without_upstream_still_reports_head(tmp_path):
    repo = tmp_path / "repo"
    _make_repo(repo)
    assert worktrees.push_evidence(str(repo)) == (None, _rev(repo, "HEAD"))
    assert worktrees.push_evidence(str(tmp_path)) == (None, None)


def test_an_empty_disk_headroom_knob_reads_as_its_default(monkeypatch, tmp_path):
    """A session's env carries the daemon's namespace emptied (env_compat.withheld_env,
    #3386); ``int("")`` must not break every worktree operation run there."""
    from viberpit import worktrees
    monkeypatch.setattr(worktrees, "_MIN_FREE_BYTES_DEFAULT", 0)
    monkeypatch.setattr(worktrees, "_MIN_FREE_INODES_DEFAULT", 0)
    monkeypatch.setenv("VIBERPIT_MIN_FREE_BYTES", "")
    monkeypatch.setenv("VIBERPIT_MIN_FREE_INODES", "")
    worktrees.check_disk_headroom(tmp_path)


class WorktreeSubmoduleRemovalTests(unittest.TestCase):
    """git refuses an unforced remove of any worktree with an initialized submodule."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.sub = root / "sub"
        _make_repo(self.sub)
        self.repo = root / "main"
        _make_repo(self.repo)
        subprocess.run(
            ["git", "-C", str(self.repo), "-c", "protocol.file.allow=always",
             "submodule", "add", "-q", str(self.sub), "sub"],
            check=True, capture_output=True)
        _git("commit", "-qm", "add sub", cwd=str(self.repo))
        self.wt = root / "wt"
        _git("worktree", "add", "-q", "-b", "feat", str(self.wt), cwd=str(self.repo))
        subprocess.run(
            ["git", "-C", str(self.wt), "-c", "protocol.file.allow=always",
             "submodule", "update", "--init", "-q"],
            check=True, capture_output=True)
        # the submodule clone's origin is `sub`, so its HEAD is on a remote
        self.subwt = self.wt / "sub"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_clean_submodule_worktree_is_removed(self) -> None:
        self.assertTrue(worktrees.remove_worktree(
            str(self.wt), owned_branch=lambda b: False))
        self.assertFalse(self.wt.exists())

    def test_submodule_with_unpushed_commit_is_kept(self) -> None:
        _git("config", "user.email", "t@example.com", cwd=str(self.subwt))
        _git("config", "user.name", "Test", cwd=str(self.subwt))
        (self.subwt / "x.txt").write_text("x\n")
        _git("add", "-A", cwd=str(self.subwt))
        _git("commit", "-qm", "local only", cwd=str(self.subwt))
        with self.assertLogs("viberpit.worktrees", level="INFO") as cm:
            self.assertFalse(worktrees.remove_worktree(
                str(self.wt), owned_branch=lambda b: False))
        self.assertTrue(self.wt.exists())
        self.assertFalse(any(r.levelname == "WARNING" for r in cm.records))

    def test_submodule_with_uncommitted_change_is_kept(self) -> None:
        (self.subwt / "README.md").write_text("changed\n")
        self.assertFalse(worktrees.remove_worktree(
            str(self.wt), owned_branch=lambda b: False))
        self.assertTrue(self.wt.exists())
