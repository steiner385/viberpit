"""Tests for reconcile_links() share/isolate behavior (T009 / T013).

Verifies:
  - Allowlisted entries from shared_base (plugins, commands, settings.json,
    settings.local.json, projects, file-history, CLAUDE.md, output-styles) are symlinked into the cfg dir;
    a private CLAUDE.md, output-styles or file-history is never deleted.
  - .credentials.json and .claude.json are NEVER symlinked (must be real files).
  - Non-allowlisted entries (e.g. sessions/, tasks/) are NOT symlinked.
  - Behavior is idempotent (calling twice raises no error, symlinks stable).
"""
import os
import unittest
from pathlib import Path
from tests.helpers import temp_env


class TestReconcileLinks(unittest.TestCase):
    # -------------------------------------------------------------------------
    # helpers
    # -------------------------------------------------------------------------
    def _seed_slot(self, name: str) -> None:
        from viberpit import paths
        from viberpit.creds import write_json_secure
        write_json_secure(paths.slot_path(name), {"accessToken": "A", "expiresAt": 9})

    def _seed_shared_base_entries(self, extras: list[str] | None = None) -> None:
        """Create extra entries in shared_base() to test isolation."""
        from viberpit import paths
        base = paths.shared_base()
        # The helpers.temp_env already creates settings.json and projects/
        # Add any additional extras for this test
        for name in (extras or []):
            entry = base / name
            if name.endswith("/"):
                entry.mkdir(exist_ok=True)
            else:
                entry.write_text("{}")

    # -------------------------------------------------------------------------
    # allowlist entries are symlinked
    # -------------------------------------------------------------------------
    def test_allowlist_entries_are_symlinked(self):
        """settings.json and projects/ (seeded by temp_env) must be symlinked."""
        with temp_env():
            from viberpit import configdir, paths
            self._seed_slot("alpha")
            cfg_dir = configdir.compose("alpha")
            shared = paths.shared_base()

            self.assertTrue((cfg_dir / "settings.json").is_symlink(),
                            "settings.json must be a symlink")
            self.assertEqual(
                Path(os.readlink(cfg_dir / "settings.json")),
                shared / "settings.json",
            )
            self.assertTrue((cfg_dir / "projects").is_symlink(),
                            "projects/ must be a symlink")
            self.assertEqual(
                Path(os.readlink(cfg_dir / "projects")),
                shared / "projects",
            )

    def test_optional_allowlist_entries_symlinked_when_present(self):
        """plugins/, commands/, and settings.local.json are symlinked when they exist."""
        with temp_env():
            from viberpit import configdir, paths
            base = paths.shared_base()
            # create optional allowlisted entries
            (base / "plugins").mkdir()
            (base / "commands").mkdir()
            (base / "settings.local.json").write_text("{}")
            self._seed_slot("alpha")
            cfg_dir = configdir.compose("alpha")

            for name in ("plugins", "commands", "settings.local.json"):
                self.assertTrue((cfg_dir / name).is_symlink(),
                                f"{name} must be a symlink")
                self.assertEqual(
                    Path(os.readlink(cfg_dir / name)),
                    base / name,
                )

    # -------------------------------------------------------------------------
    # .credentials.json and .claude.json must be REAL files
    # -------------------------------------------------------------------------
    def test_credentials_json_is_never_a_symlink(self):
        """.credentials.json must be a real file after compose()."""
        with temp_env():
            from viberpit import configdir
            self._seed_slot("alpha")
            cfg_dir = configdir.compose("alpha")
            cred = cfg_dir / ".credentials.json"
            self.assertTrue(cred.exists(), ".credentials.json must exist")
            self.assertFalse(cred.is_symlink(), ".credentials.json must NOT be a symlink")

    def test_claude_json_is_never_a_symlink(self):
        """.claude.json must be a real file after compose(), never a symlink."""
        with temp_env():
            from viberpit import configdir
            self._seed_slot("alpha")
            cfg_dir = configdir.compose("alpha")
            cj = cfg_dir / ".claude.json"
            self.assertTrue(cj.exists(), ".claude.json must exist")
            self.assertFalse(cj.is_symlink(), ".claude.json must NOT be a symlink")

    # -------------------------------------------------------------------------
    # file-history (D-9 rewind) is shared, credentials still are not
    # -------------------------------------------------------------------------
    def test_file_history_is_shared_and_credentials_still_are_not(self):
        """file-history holds file backups, not credentials: it is symlinked so a rotated
        session can still restore its files. .credentials.json / .claude.json never are."""
        with temp_env():
            from viberpit import configdir, paths
            base = paths.shared_base()
            (base / "file-history").mkdir()
            (base / ".credentials.json").write_text("{}")
            (base / ".claude.json").write_text("{}")
            self._seed_slot("alpha")
            cfg_dir = configdir.compose("alpha")
            configdir.reconcile_links("alpha")
            self.assertIn("file-history", configdir.SHARE_ALLOWLIST)
            self.assertTrue((cfg_dir / "file-history").is_symlink())
            self.assertEqual(Path(os.readlink(cfg_dir / "file-history")), base / "file-history")
            for name in (".credentials.json", ".claude.json"):
                self.assertNotIn(name, configdir.SHARE_ALLOWLIST)
                self.assertFalse((cfg_dir / name).is_symlink(), f"{name} must stay real")

    def test_file_history_is_created_in_the_shared_base_when_missing(self):
        """Without a shared dir to link, the CLI would write each account's checkpoints
        into a private dir and a rotation would silently lose them (spike §4)."""
        with temp_env():
            from viberpit import configdir, paths
            base = paths.shared_base()
            self.assertFalse((base / "file-history").exists())
            self._seed_slot("alpha")
            cfg_dir = configdir.compose("alpha")
            self.assertTrue((base / "file-history").is_dir())
            self.assertTrue((cfg_dir / "file-history").is_symlink())

    def test_a_private_file_history_is_merged_into_the_shared_one_not_deleted(self):
        """An account dir that already holds real checkpoints (an interactive `ccrun`
        session) keeps them: they move into the shared dir before the link replaces it."""
        with temp_env():
            from viberpit import configdir, paths
            base = paths.shared_base()
            (base / "file-history" / "shared-sid").mkdir(parents=True)
            self._seed_slot("alpha")
            cfg_dir = paths.account_cfg_dir("alpha")
            (cfg_dir / "file-history" / "private-sid").mkdir(parents=True)
            (cfg_dir / "file-history" / "private-sid" / "abc@v1").write_text("v0\n")
            configdir.compose("alpha")
            self.assertTrue((cfg_dir / "file-history").is_symlink())
            self.assertEqual((base / "file-history" / "private-sid" / "abc@v1").read_text(),
                             "v0\n")
            self.assertTrue((base / "file-history" / "shared-sid").is_dir())

    def test_a_colliding_private_file_history_is_left_in_place(self):
        """A session dir present in BOTH cannot be merged without overwriting one side:
        the private dir stays (unlinked) rather than losing either copy."""
        with temp_env():
            from viberpit import configdir, paths
            base = paths.shared_base()
            (base / "file-history" / "sid").mkdir(parents=True)
            (base / "file-history" / "sid" / "x@v1").write_text("shared\n")
            self._seed_slot("alpha")
            cfg_dir = paths.account_cfg_dir("alpha")
            (cfg_dir / "file-history" / "sid").mkdir(parents=True)
            (cfg_dir / "file-history" / "sid" / "x@v1").write_text("private\n")
            configdir.compose("alpha")
            self.assertFalse((cfg_dir / "file-history").is_symlink())
            self.assertEqual((cfg_dir / "file-history" / "sid" / "x@v1").read_text(),
                             "private\n")
            self.assertEqual((base / "file-history" / "sid" / "x@v1").read_text(), "shared\n")

    def test_a_collision_logs_one_info_line_naming_the_account(self):
        with temp_env():
            from viberpit import configdir, paths
            base = paths.shared_base()
            (base / "file-history" / "sid").mkdir(parents=True)
            self._seed_slot("alpha")
            cfg_dir = paths.account_cfg_dir("alpha")
            (cfg_dir / "file-history" / "sid").mkdir(parents=True)
            with self.assertLogs("viberpit.configdir", level="INFO") as logs:
                configdir.compose("alpha")
            self.assertEqual(len(logs.records), 1)
            rec = logs.records[0]
            self.assertEqual(rec.levelname, "INFO")
            self.assertIn("alpha", rec.getMessage())
            self.assertIn("sid", rec.getMessage())

    # -------------------------------------------------------------------------
    # file-history merge races (a concurrent composer, the CLI writing meanwhile)
    # -------------------------------------------------------------------------
    def _private_history(self, *sids: str) -> Path:
        from viberpit import paths
        self._seed_slot("alpha")
        (paths.shared_base() / "file-history").mkdir(exist_ok=True)
        cfg_dir = paths.account_cfg_dir("alpha")
        for sid in sids:
            (cfg_dir / "file-history" / sid).mkdir(parents=True)
            (cfg_dir / "file-history" / sid / "abc@v1").write_text(f"{sid}\n")
        return cfg_dir

    def _racing(self, before):
        """Patch the no-replace rename so *before(src, dst)* runs just ahead of it."""
        from unittest import mock
        from viberpit import configdir
        real = configdir._rename_noreplace

        def racing(src, dst):
            before(src, dst)
            return real(src, dst)
        return mock.patch.object(configdir, "_rename_noreplace", racing)

    def test_rename_noreplace_never_replaces_an_existing_destination(self):
        import tempfile
        from viberpit import configdir
        with tempfile.TemporaryDirectory() as d:
            src, dst = Path(d) / "src", Path(d) / "dst"
            src.mkdir()
            dst.mkdir()                                  # an EMPTY dir: os.rename would replace it
            with self.assertRaises(FileExistsError):
                configdir._rename_noreplace(src, dst)
            self.assertTrue(src.is_dir())

    def _race_destination_appears(self):
        """(a) Another composer creates the destination between the check and the
        rename: no nested dir, no exception, the private copy is kept."""
        with temp_env():
            from viberpit import configdir, paths
            cfg_dir = self._private_history("sid")
            shared = paths.shared_base() / "file-history"

            def appear(src, dst):
                Path(dst).mkdir(exist_ok=True)
            with self._racing(appear):
                configdir.compose("alpha")
            self.assertFalse((cfg_dir / "file-history").is_symlink())
            self.assertEqual((cfg_dir / "file-history" / "sid" / "abc@v1").read_text(), "sid\n")
            self.assertFalse((shared / "sid" / "sid").exists())
            self.assertEqual(list((shared / "sid").iterdir()), [])

    def _race_private_file_written(self):
        """(b) The CLI recreates an entry while the merge runs: the now non-empty private
        dir is not deleted, and the next compose finishes the job."""
        with temp_env():
            from viberpit import configdir, paths
            cfg_dir = self._private_history("sid")
            shared = paths.shared_base() / "file-history"

            def write(src, dst):
                (cfg_dir / "file-history" / "late-sid").mkdir(exist_ok=True)
                (cfg_dir / "file-history" / "late-sid" / "x@v1").write_text("late\n")
            with self._racing(write):
                configdir.compose("alpha")
            self.assertFalse((cfg_dir / "file-history").is_symlink())
            self.assertEqual((cfg_dir / "file-history" / "late-sid" / "x@v1").read_text(),
                             "late\n")
            self.assertEqual((shared / "sid" / "abc@v1").read_text(), "sid\n")
            configdir.reconcile_links("alpha")
            self.assertTrue((cfg_dir / "file-history").is_symlink())
            self.assertEqual((shared / "late-sid" / "x@v1").read_text(), "late\n")

    def _race_source_vanishes(self):
        """(c) Another composer moved the entry first: skipped, nothing raised."""
        with temp_env():
            from viberpit import configdir, paths
            cfg_dir = self._private_history("sid")
            shared = paths.shared_base() / "file-history"

            def vanish(src, dst):
                os.rename(src, dst)          # the other composer wins
            with self._racing(vanish):
                configdir.compose("alpha")
            self.assertTrue((cfg_dir / "file-history").is_symlink())
            self.assertEqual((shared / "sid" / "abc@v1").read_text(), "sid\n")

    def _fallback(self):
        """Force the exists-check + os.rename fallback (no renameat2)."""
        from unittest import mock
        from viberpit import configdir
        return mock.patch.object(configdir, "_renameat2", lambda: None)

    def test_a_shared_child_appearing_mid_merge_keeps_the_private_dir(self):
        self._race_destination_appears()

    def test_a_shared_child_appearing_mid_merge_keeps_the_private_dir_on_fallback(self):
        with self._fallback():
            self._race_destination_appears()

    def test_a_file_written_into_the_private_dir_mid_merge_is_kept(self):
        self._race_private_file_written()

    def test_a_file_written_into_the_private_dir_mid_merge_is_kept_on_fallback(self):
        with self._fallback():
            self._race_private_file_written()

    def test_a_source_vanishing_mid_merge_is_skipped(self):
        self._race_source_vanishes()

    def test_a_source_vanishing_mid_merge_is_skipped_on_fallback(self):
        with self._fallback():
            self._race_source_vanishes()

    def test_fallback_reports_a_vanished_source_before_an_existing_destination(self):
        import tempfile
        from viberpit import configdir
        with tempfile.TemporaryDirectory() as d, self._fallback():
            src, dst = Path(d) / "gone", Path(d) / "dst"
            dst.mkdir()
            with self.assertRaises(FileNotFoundError):
                configdir._rename_noreplace(src, dst)
            src.mkdir()
            with self.assertRaises(FileExistsError):
                configdir._rename_noreplace(src, dst)

    def test_an_entry_recreated_between_rmdir_and_link_never_fails_the_compose(self):
        """The CLI recreates file-history after the merge emptied and removed it: the
        symlink cannot be made, the spawn still composes, the next compose links it."""
        from unittest import mock
        with temp_env():
            from viberpit import configdir
            cfg_dir = self._private_history("sid")
            real_rmdir = os.rmdir

            def rmdir_then_recreate(path, *a, **kw):
                real_rmdir(path, *a, **kw)
                if Path(path) == cfg_dir / "file-history":
                    os.mkdir(path)
            with mock.patch.object(configdir.os, "rmdir", rmdir_then_recreate):
                configdir.compose("alpha")
            self.assertFalse((cfg_dir / "file-history").is_symlink())
            self.assertTrue((cfg_dir / "file-history").is_dir())
            configdir.reconcile_links("alpha")
            self.assertTrue((cfg_dir / "file-history").is_symlink())

    def test_a_regular_file_named_file_history_is_kept_and_logged(self):
        with temp_env():
            from viberpit import configdir, paths
            self._seed_slot("alpha")
            cfg_dir = paths.account_cfg_dir("alpha")
            cfg_dir.mkdir(parents=True, exist_ok=True)
            (cfg_dir / "file-history").write_text("not a dir\n")
            with self.assertLogs("viberpit.configdir", level="INFO") as logs:
                configdir.compose("alpha")
            self.assertEqual((cfg_dir / "file-history").read_text(), "not a dir\n")
            self.assertEqual(len(logs.records), 1)
            self.assertEqual(logs.records[0].levelname, "INFO")
            self.assertIn("alpha", logs.records[0].getMessage())
            self.assertIn("file-history", logs.records[0].getMessage())

    def test_a_cross_device_merge_keeps_the_private_dir(self):
        import errno
        from unittest import mock
        with temp_env():
            from viberpit import configdir
            cfg_dir = self._private_history("sid")

            def exdev(src, dst):
                raise OSError(errno.EXDEV, "Invalid cross-device link")
            with mock.patch.object(configdir, "_rename_noreplace", exdev):
                configdir.compose("alpha")
            self.assertFalse((cfg_dir / "file-history").is_symlink())
            self.assertEqual((cfg_dir / "file-history" / "sid" / "abc@v1").read_text(), "sid\n")

    # -------------------------------------------------------------------------
    # CLAUDE.md (D-13): the user memory file is shared, a private one is kept
    # -------------------------------------------------------------------------
    def test_user_claude_md_is_shared_and_credentials_still_are_not(self):
        """The CLI reads user memory from $CLAUDE_CONFIG_DIR/CLAUDE.md, so every account
        links the one shared file (D-13 spike §1/§4)."""
        with temp_env():
            from viberpit import configdir, paths
            base = paths.shared_base()
            (base / "CLAUDE.md").write_text("# user\n")
            (base / ".credentials.json").write_text("{}")
            self._seed_slot("alpha")
            cfg_dir = configdir.compose("alpha")
            self.assertIn("CLAUDE.md", configdir.SHARE_ALLOWLIST)
            self.assertTrue((cfg_dir / "CLAUDE.md").is_symlink())
            self.assertEqual(Path(os.readlink(cfg_dir / "CLAUDE.md")), base / "CLAUDE.md")
            self.assertEqual((cfg_dir / "CLAUDE.md").read_text(), "# user\n")
            for name in (".credentials.json", ".claude.json"):
                self.assertFalse((cfg_dir / name).is_symlink(), f"{name} must stay real")

    def test_user_claude_md_links_even_before_the_shared_file_exists(self):
        """A dangling link loads nothing (pinned by server/tests/test_memory_cli_contract.py),
        so the link is made up front: a shared file created later reaches every account with
        no recompose. The shared file itself is never invented."""
        with temp_env():
            from viberpit import configdir, paths
            base = paths.shared_base()
            self._seed_slot("alpha")
            cfg_dir = configdir.compose("alpha")
            self.assertFalse((base / "CLAUDE.md").exists())
            self.assertFalse((base / "CLAUDE.md").is_symlink())
            self.assertTrue((cfg_dir / "CLAUDE.md").is_symlink())
            self.assertEqual(Path(os.readlink(cfg_dir / "CLAUDE.md")), base / "CLAUDE.md")
            (base / "CLAUDE.md").write_text("later\n")
            self.assertEqual((cfg_dir / "CLAUDE.md").read_text(), "later\n")
            configdir.reconcile_links("alpha")  # idempotent once the target appears
            self.assertEqual(Path(os.readlink(cfg_dir / "CLAUDE.md")), base / "CLAUDE.md")

    def test_a_private_claude_md_is_kept_not_deleted_and_logged(self):
        """A real CLAUDE.md in an account dir (an interactive run's /memory) is user
        content: never deleted, never merged, never replaced by the link."""
        for shared_exists in (True, False):
            with self.subTest(shared_exists=shared_exists), temp_env():
                from viberpit import configdir, paths
                base = paths.shared_base()
                if shared_exists:
                    (base / "CLAUDE.md").write_text("shared\n")
                self._seed_slot("alpha")
                cfg_dir = paths.account_cfg_dir("alpha")
                cfg_dir.mkdir(parents=True, exist_ok=True)
                (cfg_dir / "CLAUDE.md").write_text("private\n")
                with self.assertLogs("viberpit.configdir", level="INFO") as logs:
                    configdir.compose("alpha")
                self.assertFalse((cfg_dir / "CLAUDE.md").is_symlink())
                self.assertEqual((cfg_dir / "CLAUDE.md").read_text(), "private\n")
                if shared_exists:
                    self.assertEqual((base / "CLAUDE.md").read_text(), "shared\n")
                else:
                    self.assertFalse((base / "CLAUDE.md").exists())
                self.assertEqual(len(logs.records), 1)
                rec = logs.records[0]
                self.assertEqual(rec.levelname, "INFO")
                self.assertIn("alpha", rec.getMessage())
                self.assertIn("CLAUDE.md", rec.getMessage())

    def test_a_private_claude_md_written_before_the_link_never_fails_the_compose(self):
        from unittest import mock
        with temp_env():
            from viberpit import configdir, paths
            self._seed_slot("alpha")
            cfg_dir = paths.account_cfg_dir("alpha")
            real = Path.symlink_to

            def racing(self_path, target, *a, **kw):
                if self_path.name == "CLAUDE.md":
                    self_path.write_text("private\n")  # the CLI wins the race
                return real(self_path, target, *a, **kw)
            with mock.patch.object(Path, "symlink_to", racing):
                configdir.compose("alpha")
            self.assertFalse((cfg_dir / "CLAUDE.md").is_symlink())
            self.assertEqual((cfg_dir / "CLAUDE.md").read_text(), "private\n")

    # -------------------------------------------------------------------------
    # output-styles (D-16a): the user style dir is shared, a private one is kept
    # -------------------------------------------------------------------------
    def test_user_output_styles_are_shared(self):
        """The CLI reads user styles from $CLAUDE_CONFIG_DIR/output-styles, so a style in
        ~/.claude/output-styles reaches every account (D-16 spike §3.1)."""
        with temp_env():
            from viberpit import configdir, paths
            base = paths.shared_base()
            (base / "output-styles").mkdir()
            (base / "output-styles" / "terse.md").write_text("---\nname: Terse\n---\n")
            self._seed_slot("alpha")
            cfg_dir = configdir.compose("alpha")
            self.assertIn("output-styles", configdir.SHARE_ALLOWLIST)
            self.assertTrue((cfg_dir / "output-styles").is_symlink())
            self.assertEqual(Path(os.readlink(cfg_dir / "output-styles")),
                             base / "output-styles")
            self.assertTrue((cfg_dir / "output-styles" / "terse.md").is_file())

    def test_output_styles_are_not_linked_or_invented_while_the_shared_dir_is_missing(self):
        with temp_env():
            from viberpit import configdir, paths
            self._seed_slot("alpha")
            cfg_dir = configdir.compose("alpha")
            self.assertFalse((paths.shared_base() / "output-styles").exists())
            self.assertFalse(os.path.lexists(cfg_dir / "output-styles"))

    def test_a_private_output_styles_dir_is_kept_not_deleted_and_logged(self):
        """An account's real output-styles dir is user content: never deleted, never
        merged, never replaced by the link (the D-13 CLAUDE.md rule)."""
        with temp_env():
            from viberpit import configdir, paths
            base = paths.shared_base()
            (base / "output-styles").mkdir()
            (base / "output-styles" / "shared.md").write_text("shared\n")
            self._seed_slot("alpha")
            cfg_dir = paths.account_cfg_dir("alpha")
            (cfg_dir / "output-styles").mkdir(parents=True)
            (cfg_dir / "output-styles" / "mine.md").write_text("private\n")
            with self.assertLogs("viberpit.configdir", level="INFO") as logs:
                configdir.compose("alpha")
            self.assertFalse((cfg_dir / "output-styles").is_symlink())
            self.assertEqual((cfg_dir / "output-styles" / "mine.md").read_text(), "private\n")
            self.assertFalse((base / "output-styles" / "mine.md").exists())
            msgs = [r.getMessage() for r in logs.records if r.levelname == "INFO"]
            self.assertTrue(any("share_kept_private" in m and "alpha" in m
                                and "output-styles" in m for m in msgs), msgs)

    def test_a_wrong_claude_md_link_is_repointed_at_the_shared_file(self):
        with temp_env():
            from viberpit import configdir, paths
            base = paths.shared_base()
            self._seed_slot("alpha")
            cfg_dir = paths.account_cfg_dir("alpha")
            cfg_dir.mkdir(parents=True, exist_ok=True)
            (cfg_dir / "CLAUDE.md").symlink_to("/dev/null")
            with self.assertLogs("viberpit.configdir", level="INFO") as logs:
                configdir.reconcile_links("alpha")
            self.assertEqual(Path(os.readlink(cfg_dir / "CLAUDE.md")), base / "CLAUDE.md")
            # A re-point is logged, so a shared-base mismatch between hosts is visible.
            msgs = [r.getMessage() for r in logs.records if r.levelname == "INFO"]
            self.assertTrue(any("relinked" in m and "alpha" in m and "CLAUDE.md" in m
                                and "/dev/null" in m for m in msgs), msgs)

    def test_a_wrong_link_vanishing_before_the_repoint_never_fails_the_compose(self):
        """Another composer (dobby and rocky share the store over sshfs) may remove the
        wrong link between the readlink and the unlink."""
        from unittest import mock
        with temp_env():
            from viberpit import configdir, paths
            base = paths.shared_base()
            self._seed_slot("alpha")
            cfg_dir = paths.account_cfg_dir("alpha")
            cfg_dir.mkdir(parents=True, exist_ok=True)
            (cfg_dir / "CLAUDE.md").symlink_to("/dev/null")
            real = os.readlink

            def racing(p, *a, **kw):
                out = real(p, *a, **kw)
                if Path(p) == cfg_dir / "CLAUDE.md":
                    os.unlink(p)  # the other composer got there first
                return out
            with mock.patch.object(configdir.os, "readlink", racing):
                configdir.reconcile_links("alpha")
            self.assertEqual(Path(os.readlink(cfg_dir / "CLAUDE.md")), base / "CLAUDE.md")

    # -------------------------------------------------------------------------
    # skills / agents: user-authored dirs shared like output-styles
    # -------------------------------------------------------------------------
    def test_skills_dir_is_shared(self):
        with temp_env():
            from viberpit import configdir, paths
            base = paths.shared_base()
            (base / "skills" / "foo").mkdir(parents=True)
            (base / "skills" / "foo" / "SKILL.md").write_text("---\nname: foo\n---\n")
            self._seed_slot("alpha")
            cfg_dir = configdir.compose("alpha")
            self.assertTrue((cfg_dir / "skills").is_symlink())
            self.assertEqual(Path(os.readlink(cfg_dir / "skills")), base / "skills")
            self.assertTrue((cfg_dir / "skills" / "foo" / "SKILL.md").is_file())

    def test_agents_dir_is_shared(self):
        with temp_env():
            from viberpit import configdir, paths
            base = paths.shared_base()
            (base / "agents").mkdir()
            (base / "agents" / "x.md").write_text("---\nname: x\n---\n")
            self._seed_slot("alpha")
            cfg_dir = configdir.compose("alpha")
            self.assertTrue((cfg_dir / "agents").is_symlink())
            self.assertEqual(Path(os.readlink(cfg_dir / "agents")), base / "agents")
            self.assertTrue((cfg_dir / "agents" / "x.md").is_file())

    def test_private_skills_dir_is_kept(self):
        with temp_env():
            from viberpit import configdir, paths
            base = paths.shared_base()
            (base / "skills").mkdir()
            self._seed_slot("alpha")
            cfg_dir = paths.account_cfg_dir("alpha")
            (cfg_dir / "skills" / "mine").mkdir(parents=True)
            (cfg_dir / "skills" / "mine" / "SKILL.md").write_text("private\n")
            configdir.reconcile_links("alpha")
            self.assertFalse((cfg_dir / "skills").is_symlink())
            self.assertEqual((cfg_dir / "skills" / "mine" / "SKILL.md").read_text(), "private\n")
            self.assertEqual(configdir.private_user_dirs("alpha"), {"skills"})

    def test_private_user_dirs_empty_when_all_linked(self):
        with temp_env():
            from viberpit import configdir, paths
            (paths.shared_base() / "skills").mkdir()
            self._seed_slot("alpha")
            configdir.compose("alpha")
            self.assertEqual(configdir.private_user_dirs("alpha"), set())

    def test_skills_not_linked_when_base_missing(self):
        with temp_env():
            from viberpit import configdir, paths
            self._seed_slot("alpha")
            cfg_dir = configdir.compose("alpha")
            self.assertFalse((paths.shared_base() / "skills").exists())
            self.assertFalse(os.path.lexists(cfg_dir / "skills"))

    # -------------------------------------------------------------------------
    # non-allowlist entries are NOT symlinked
    # -------------------------------------------------------------------------
    def test_non_allowlist_entries_not_symlinked(self):
        """Dirs like sessions/, tasks/ must NOT appear as symlinks in the cfg dir."""
        with temp_env():
            from viberpit import configdir, paths
            base = paths.shared_base()
            # create non-allowlisted entries in shared_base
            (base / "sessions").mkdir()
            (base / "tasks").mkdir()
            (base / "some-random-file.txt").write_text("data")
            self._seed_slot("alpha")
            cfg_dir = configdir.compose("alpha")

            for name in ("sessions", "tasks", "some-random-file.txt"):
                entry = cfg_dir / name
                self.assertFalse(
                    entry.exists() or entry.is_symlink(),
                    f"{name} must NOT be present in cfg dir (not in allowlist)",
                )

    # -------------------------------------------------------------------------
    # idempotency
    # -------------------------------------------------------------------------
    def test_reconcile_links_is_idempotent(self):
        """Calling reconcile_links multiple times must not raise and must leave stable links."""
        with temp_env():
            from viberpit import configdir
            self._seed_slot("alpha")
            cfg_dir = configdir.compose("alpha")
            # call reconcile again
            configdir.reconcile_links("alpha")
            configdir.reconcile_links("alpha")
            # symlinks still correct
            self.assertTrue((cfg_dir / "settings.json").is_symlink())
            self.assertFalse((cfg_dir / ".credentials.json").is_symlink())
            self.assertFalse((cfg_dir / ".claude.json").is_symlink())

    def test_reconcile_links_replaces_wrong_symlink(self):
        """A symlink pointing to the wrong target is corrected by reconcile_links."""
        with temp_env():
            from viberpit import configdir, paths
            base = paths.shared_base()
            self._seed_slot("alpha")
            cfg_dir = configdir.compose("alpha")
            # Manually point settings.json symlink to a wrong target
            (cfg_dir / "settings.json").unlink()
            (cfg_dir / "settings.json").symlink_to("/dev/null")
            # reconcile should fix it
            configdir.reconcile_links("alpha")
            self.assertEqual(
                Path(os.readlink(cfg_dir / "settings.json")),
                base / "settings.json",
            )

    # -------------------------------------------------------------------------
    # two accounts: their cfg dirs are independent
    # -------------------------------------------------------------------------
    # -------------------------------------------------------------------------
    # stale over-share symlinks are pruned
    # -------------------------------------------------------------------------
    def test_stale_overshare_symlinks_are_pruned(self):
        """reconcile_links() removes stale symlinks into shared_base that are not allowlisted.

        Simulates a cfg dir composed by old code that symlinked sessions/ and tasks/
        (which are NOT in SHARE_ALLOWLIST).  After reconcile_links(), those stale
        symlinks must be gone.  Allowlist entries (plugins/, projects) and real files
        (.credentials.json, .claude.json) must be untouched.
        """
        with temp_env():
            from viberpit import configdir, paths
            from viberpit.creds import write_json_secure

            base = paths.shared_base()

            # Create non-allowlisted dirs in shared_base (mimicking old over-sharing)
            (base / "sessions").mkdir()
            (base / "tasks").mkdir()

            # Ensure an allowlist entry exists in shared_base so we can verify it
            (base / "plugins").mkdir()

            # Seed credentials slot so compose() can write .credentials.json
            write_json_secure(paths.slot_path("alpha"),
                              {"accessToken": "stale-test-A", "expiresAt": 9})

            # Build the cfg dir ourselves (as old code would have done) with stale symlinks
            cfg_dir = paths.account_cfg_dir("alpha")
            cfg_dir.mkdir(parents=True, exist_ok=True)
            (cfg_dir / "sessions").symlink_to(base / "sessions")
            (cfg_dir / "tasks").symlink_to(base / "tasks")

            # Also seed real files that must be preserved (.credentials.json / .claude.json)
            (cfg_dir / ".credentials.json").write_text('{"accessToken":"stale-test-A"}')
            (cfg_dir / ".claude.json").write_text('{}')

            # --- call reconcile_links (the function under test) ---
            configdir.reconcile_links("alpha")

            # Stale over-share symlinks must be gone
            self.assertFalse(
                (cfg_dir / "sessions").exists() or (cfg_dir / "sessions").is_symlink(),
                "sessions symlink must be pruned (stale over-share)",
            )
            self.assertFalse(
                (cfg_dir / "tasks").exists() or (cfg_dir / "tasks").is_symlink(),
                "tasks symlink must be pruned (stale over-share)",
            )

            # Allowlist symlinks (plugins, projects, settings.json) must be present
            self.assertTrue((cfg_dir / "plugins").is_symlink(),
                            "plugins must be a symlink (allowlist)")
            self.assertTrue((cfg_dir / "projects").is_symlink(),
                            "projects must be a symlink (allowlist)")
            self.assertTrue((cfg_dir / "settings.json").is_symlink(),
                            "settings.json must be a symlink (allowlist)")

            # Real files must not be touched
            self.assertTrue((cfg_dir / ".credentials.json").exists(),
                            ".credentials.json must still exist")
            self.assertFalse((cfg_dir / ".credentials.json").is_symlink(),
                             ".credentials.json must remain a real file")
            self.assertTrue((cfg_dir / ".claude.json").exists(),
                            ".claude.json must still exist")
            self.assertFalse((cfg_dir / ".claude.json").is_symlink(),
                             ".claude.json must remain a real file")

    def test_two_accounts_have_independent_cfg_dirs(self):
        """Each account's cfg dir is isolated — symlinks point to the same shared base but real
        files (.credentials.json, .claude.json) are separate files."""
        with temp_env():
            from viberpit import configdir, paths
            from viberpit.creds import write_json_secure
            for name in ("alpha", "beta"):
                write_json_secure(paths.slot_path(name),
                                  {"accessToken": f"{name}-A", "expiresAt": 9})
            cfg_alpha = configdir.compose("alpha")
            cfg_beta = configdir.compose("beta")

            # credentials are separate real files (different inodes or at least different paths)
            self.assertNotEqual(cfg_alpha / ".credentials.json", cfg_beta / ".credentials.json")
            self.assertFalse((cfg_alpha / ".credentials.json").is_symlink())
            self.assertFalse((cfg_beta / ".credentials.json").is_symlink())

            # settings.json symlinks both point to the same shared source
            shared_settings = paths.shared_base() / "settings.json"
            self.assertEqual(
                Path(os.readlink(cfg_alpha / "settings.json")), shared_settings
            )
            self.assertEqual(
                Path(os.readlink(cfg_beta / "settings.json")), shared_settings
            )
