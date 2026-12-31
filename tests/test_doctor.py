"""Doctor is offline. Only the temporary Git repositories use a real command."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import doctor
import flow


class Doctor(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        # No test may look up the operator's real Codex home or launch their CLI.
        env = patch.dict(os.environ, CODEX_HOME=str(self.root))
        env.start()
        self.addCleanup(env.stop)

    def check(self, **args):
        rows = doctor.check(**args)
        self.assertTrue(all(set(row) == {"name", "level", "message"} for row in rows))
        self.assertEqual(len(rows), len({row["name"] for row in rows}))
        self.assertNotIn("HIDDEN_TEST_SECRET", json.dumps(rows))
        return {row["name"]: row["level"] for row in rows}

    @patch("doctor._codex")
    def test_missing_skills_detected_before_start(self, _):
        copy = self.root.resolve() / "skills"
        shutil.copytree(doctor.SKILLS, copy)
        with patch("doctor.SKILLS", copy):
            self.assertEqual(self.check()["skills"], "ok")
            for name in ("rsi-leader/performance-planning/SKILL.md",
                         "rsi-developer/ascend-profiling/SKILL.md", "rsi-reviewer/SKILL.md",
                         "rsi-reviewer/independent-code-review/references/domains/compiler.md"):
                with self.subTest(name=name):
                    skill = copy / name
                    skill.rename(skill.with_suffix(".missing"))
                    self.assertEqual(self.check()["skills"], "error")
                    skill.with_suffix(".missing").rename(skill)

    @patch("doctor.sys.platform", "darwin")
    def test_unsupported_host_and_storage_are_reported_without_creating_runs(self):
        runs = self.root / "other" / "runs"
        checks = self.check(runs=runs, min_free_gib=1e16, assets=self.root)
        self.assertEqual(checks["linux"], "error")
        self.assertEqual(checks["runs"], "ok")
        self.assertEqual(checks["separation"], "error")
        self.assertEqual(checks["disk"], "error")
        self.assertFalse(runs.parent.exists())
        self.assertNotIn("devices", checks)
        self.assertEqual(self.check(runs=self.root, assets=self.root / "assets")["separation"], "error")
        self.assertEqual(self.check(runs=self.root, assets=self.root)["separation"], "error")
        file = self.root / "not-a-directory"
        file.touch()
        checks = self.check(runs=file / "runs", assets=file)
        self.assertEqual(checks["assets"], "error")
        self.assertEqual(checks["runs"], "error")

    @patch("doctor._codex")
    def test_inspect_only_committed_git_files(self, _):
        def git(*args):
            return flow.git(self.root, "-c", "user.name=Test", "-c", "user.email=test@example.org",
                            *args).strip().decode()

        git("init", "-q")
        self.assertEqual(self.check(repo=self.root)["repo"], "error")
        (self.root / "file").write_text("value")
        git("add", "file")
        git("commit", "-qm", "base")
        # Stage an unsupported entry without creating a filesystem symlink.
        blob = git("rev-parse", "HEAD:file")
        git("update-index", "--add", "--cacheinfo", f"120000,{blob},bad-link")
        self.assertEqual(self.check(repo=self.root)["repo"], "ok")
        git("commit", "-qm", "link")
        self.assertEqual(self.check(repo=self.root)["repo"], "error")

    @patch("doctor.sys.platform", "linux")
    @patch("doctor.os.geteuid", return_value=0, create=True)
    def test_codex_sandbox_has_no_auth_mount_and_never_starts_a_model(self, _):
        cli = self.root / "bin/codex"
        cli.parent.mkdir()
        cli.touch()
        (self.root / "auth.json").write_text("HIDDEN_TEST_SECRET")
        resources = self.root / "codex-resources"
        resources.mkdir()
        bwrap = resources / "bwrap"
        bwrap.touch(mode=0o700)

        def probe(*args, **kwargs):
            if args[0] == str(bwrap):
                self.assertIn("--unshare-user", args)
                self.assertNotIn("auth.json", str(args))
                self.assertNotIn("HIDDEN_TEST_SECRET", str(kwargs))
                if "--version" in args:
                    self.assertIn("--ro-bind", args)
                    self.assertIn("/tools/codex-resources", args)
                    return None  # Host wrapper cannot run at /tools/bin/codex.
            if args[0] == cli.resolve():
                self.assertIn(args[1:], [("login", "status"), ("exec", "--help"), ("exec", "resume", "--help")])
            return b"HIDDEN_TEST_SECRET --output-schema"

        with patch("doctor.shutil.which", side_effect=lambda tool: str(cli) if tool == "codex" else None), \
             patch("doctor._probe", side_effect=probe):
            checks = self.check()
            self.assertEqual(checks["codex-exec"], "ok")
            self.assertEqual(checks["codex-auth"], "ok")
            self.assertEqual(checks["bwrap"], "ok")
            self.assertEqual(checks["codex-sandbox"], "error")
            self.assertNotIn("torch", checks)

    @patch("doctor.sys.platform", "linux")
    @patch("doctor.os.geteuid", return_value=1000, create=True)
    def test_missing_auth_incompatible_cli_and_namespace_denial(self, _):
        with patch("doctor.shutil.which", return_value=sys.executable), \
             patch("doctor._probe", return_value=None):
            checks = self.check()
            self.assertEqual(checks["codex-auth"], "error")
            self.assertEqual(checks["codex-exec"], "error")
            self.assertEqual(checks["bwrap"], "error")

    def test_timeout_does_not_leak_cli_output(self):
        with patch("doctor.subprocess.run", side_effect=subprocess.TimeoutExpired(
                ["git", "--version"], 1, output=b"HIDDEN_TEST_SECRET")):
            self.assertIsNone(doctor._probe("git", "--version"))

    @unittest.skipUnless(sys.platform.startswith("linux"), "Linux device settings use fcntl")
    def test_ascend_requires_assets_devices_and_isolation_without_launching_training(self):
        with patch("doctor._codex"), patch("doctor._probe", return_value=b"") as probe, \
             patch("doctor.ctypes.CDLL", side_effect=OSError), patch("doctor.os.geteuid", return_value=0), \
             patch.dict(os.environ, ASCEND_RT_VISIBLE_DEVICES="0,1,2,3,4,5,6,0", ASCEND_HOME_PATH=""):
            checks = self.check(ascend=True, runs=Path("/tmp/runs"))
            for key in ("devices", "cann", "assets", "seccomp", "mount-paths"):
                self.assertEqual(checks[key], "error")
            self.assertIn("training-box", checks)
            self.assertEqual(checks["torch"], "ok")
            for call in probe.call_args_list:
                self.assertNotIn("torch.distributed.run", call.args)
                self.assertNotIn("preflight.py", call.args)
            with patch.dict(os.environ, ASCEND_RT_VISIBLE_DEVICES="7,6,5,4,3,2,1,0"), \
                 patch("doctor.os.access", return_value=True):
                self.assertEqual(self.check(ascend=True)["devices"], "ok")
