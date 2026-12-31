"""New runs opt into overrides explicitly. Existing role sessions keep their settings."""
from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

import flow
import rsi
import settings


class Options(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.cfg = self.base / "model.json"

    def args(self, *argv):
        with patch.object(sys, "argv", ["rsi", *map(str, argv)]):
            return rsi.arguments()

    def test_file_defaults_role_overrides_and_cli_precedence(self):
        data = dict(model="base-v1", effort="medium", roles={"reviewer": {"effort": "high"},
                                                            "leader": {"model": "plan"}})
        flow.save(self.cfg, data)
        profile = rsi.runtime_options(self.args("task.json", "--config", self.cfg, "--backend", "local"))
        self.assertEqual(profile["roles"]["developer"], {"model": "base-v1", "effort": "medium"})
        self.assertEqual(profile["roles"]["reviewer"]["effort"], "high")
        self.assertEqual(profile["roles"]["leader"]["model"], "plan")
        for item in settings.models(self.cfg, model="all", effort="low").values():
            self.assertEqual(item, dict(model="all", effort="low"))

    def test_legacy_role_config_resolves_to_leader_and_rejects_ambiguity(self):
        legacy = {"intake": {"model": "planner", "effort": "high"}}
        flow.save(self.cfg, {"roles": legacy})
        roles = settings.models(self.cfg)
        self.assertEqual(set(roles), {"leader", "developer", "reviewer"})
        self.assertEqual(roles["leader"], legacy["intake"])
        with self.assertRaisesRegex(ValueError, "both leader and intake"):
            settings.models({"roles": dict(legacy, leader={})})

    def test_reject_typos_empty_tokens_and_duplicate_keys(self):
        for raw in ('{"model":"a","model":"b"}', 'null', '[]', '{"roles":false}', '{"api_key":"secret"}',
                    '{"roles":{"owner":{}}}', '{"roles":{"leader":{"reasoning":"high"}}}',
                    '{"effort":null}', '{"model":"--invalid"}', '{"effort":"foo\\nbar"}'):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                self.cfg.write_text(raw)
                settings.models(self.cfg)

    def test_saved_backend_assets_and_models_are_immutable(self):
        profile = rsi.runtime_options(self.args("task.json", "--backend", "ascend", "--assets", self.base,
                                                "--model", "example", "--rounds", 12))
        for change in (("--backend", "local"), ("--assets", self.base.parent), ("--effort", "low")):
            with self.subTest(change=change), self.assertRaises(ValueError):
                rsi.runtime_options(self.args("--resume", self.base, *change), profile)
        restored = rsi.runtime_options(self.args("--resume", self.base, "--rounds", 15), profile)
        self.assertEqual(restored, dict(profile, rounds=15))

    def test_invalid_limits(self):
        for key, value in (("--min-free-gib", "nan"), ("--rounds", "0"), ("--timeout", "0"),
                           ("--retries", "6"), ("--retry-delay", "0")):
            with self.subTest(key=key), self.assertRaises(ValueError):
                rsi.runtime_options(self.args("--doctor", key, value))

    def test_failed_automatic_check_never_creates_a_run(self):
        directory = self.base / "output"
        with patch("doctor.check", return_value=[dict(level="error", name="cli", message="missing")]), \
                patch("rsi.Codex") as codex:
            self.assertEqual(rsi.execute(self.args("task.json", "--runs", directory, "--backend", "local")), 2)
        self.assertFalse(directory.exists())
        codex.assert_not_called()

    def test_doctor_json_and_legacy_alias(self):
        stream = io.StringIO()
        with patch("doctor.check", return_value=[]) as check, redirect_stdout(stream):
            args = self.args("--doctor", "--json", "--wln")
            self.assertEqual(rsi.execute(args), 0)
        self.assertTrue(check.call_args.kwargs["ascend"])
        self.assertEqual(json.loads(stream.getvalue())["backend"], "ascend")

    @unittest.skipUnless(sys.platform in ("linux", "win32"), "supported file lock")
    def test_lock_and_offline_export(self):
        with rsi.run_lock(self.base), self.assertRaisesRegex(ValueError, "already using"):
            with rsi.run_lock(self.base):
                self.fail("second controller acquired the lock")
        (self.base / "controller").mkdir()
        flow.save(self.base / "controller/state.json", dict(status="error", stage="export", round=1))
        with patch("rsi.Codex") as codex, patch("doctor.check") as check, patch("flow.resume", return_value=0):
            self.assertEqual(rsi.execute(self.args("--resume", self.base), self.base), 0)
            codex.assert_not_called()
            check.assert_not_called()

    def test_status_does_not_demand_auth_or_output_the_full_registry(self):
        (self.base / "controller").mkdir()
        flow.save(self.base / "controller/state.json", dict(status="paused", stage="develop", round=3,
                                                           registry=["NOT_FOR_DISPLAY"]))
        with patch("doctor.check") as check, patch.object(sys, "argv", ["rsi", "--status", str(self.base), "--json"]), \
                redirect_stdout(io.StringIO()) as stream:
            self.assertEqual(rsi.main(), 0)
        check.assert_not_called()
        self.assertNotIn("NOT_FOR_DISPLAY", stream.getvalue())
        self.assertEqual(json.loads(stream.getvalue())["status"], "paused")
