"""Failure boundaries for Codex calls and offline controller recovery."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import agents
import flow
import recovery


class Upgrade(unittest.TestCase):
    def test_conflicting_leader_records_never_overwrite_each_other(self):
        for conflict in ("sessions", "workspace", "homes", "skills"):
            with self.subTest(conflict=conflict), tempfile.TemporaryDirectory() as tmp:
                out = Path(tmp)
                old = out / "agents/intake"
                home = out / "controller/homes/intake"
                skills = old / ".agents/skills"
                sessions = out / "controller/sessions.json"
                (skills / "rsi-intake").mkdir(parents=True)
                home.mkdir(parents=True)
                ids = {"intake": "one"}
                if conflict == "sessions":
                    ids["leader"] = "two"
                else:
                    {"workspace": old.with_name("leader"), "homes": home.with_name("leader"),
                     "skills": skills / "rsi-leader"}[conflict].mkdir()
                flow.save(sessions, ids)
                with self.assertRaisesRegex(ValueError, "Conflicting"):
                    recovery.migrate_leader(out)
                self.assertTrue((skills / "rsi-intake").is_dir())
                self.assertTrue(home.is_dir())
                self.assertEqual(flow.load(sessions), ids)

    def test_interrupted_migration_can_be_retried(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            (out / "agents/intake/.agents/skills/rsi-leader").mkdir(parents=True)
            (out / "controller/homes/leader").mkdir(parents=True)
            sessions = out / "controller/sessions.json"
            flow.save(sessions, {"intake": "one"})
            with patch("recovery.save", side_effect=OSError), self.assertRaises(OSError):
                recovery.migrate_leader(out)
            recovery.migrate_leader(out)
            recovery.migrate_leader(out)
            self.assertEqual(flow.load(sessions), {"leader": "one"})
            self.assertTrue((out / "agents/leader/.agents/skills/rsi-leader").is_dir())


class Transport(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.run = Path(tmp.name)
        self.root = self.run / "agents/leader"
        (self.root / "outbox").mkdir(parents=True)
        self.session = str(uuid4())
        self.attempts = []
        self.logs = []

    def simulate(self, *steps):
        def mount(root, call, *_):
            self.logs.append(call)
            return ["codex"]

        with patch("agents._mounts", side_effect=mount), patch("agents.subprocess.Popen") as popen, \
                patch("recovery.time.sleep") as sleep:
            def respond(*args, **kwargs):
                self.attempts.append(popen.call_args.args[0])
                failure = steps[len(self.attempts) - 1]
                call = self.logs[-1]
                events = [dict(type="thread.started", thread_id=self.session)]
                if failure:
                    if failure == "duplicate":
                        events *= 2
                    if failure in ("tool", "quota"):
                        events.append(dict(type="item.started"))
                    if failure == "job":
                        (call / "channel/submitted.json").write_text("{}")
                    if failure == "answer":
                        (call / "answer.json").write_text("{}")
                    message = "HTTP 403 unauthorized" if failure == "auth" else "HTTP 503"
                    if failure == "quota":
                        message = "You’ve hit your usage limit. Try again at Jan 6th, 2027 9:38 AM."
                    if failure == "context":
                        message = "context_length_exceeded"
                    events.append(dict(type="turn.failed", error=dict(message=message)))
                else:
                    (call / "answer.json").write_text('{"report":"ok"}')
                popen.return_value.returncode = int(bool(failure))
                stream = popen.call_args.kwargs["stdout"]
                for row in events:
                    stream.write((json.dumps(row) + "\n").encode())

            popen.return_value.communicate.side_effect = respond
            ask = agents.Codex(30, retries=2)
            result = ask("analyze", self.root, {}, {})
            self.assertEqual(ask.log_ids, [call.parent.name for call in self.logs])
            self.assertEqual(result, {"report": "ok"})
            return [c.args[0] for c in sleep.call_args_list]

    def test_two_retries_keep_session_and_distinct_logs(self):
        self.assertEqual(self.simulate("network", "network", None), [5, 10])
        self.assertEqual(len(set(self.logs)), 3)
        for cmd in self.attempts[1:]:
            self.assertEqual(cmd[-3:], ["resume", self.session, "-"])
        self.assertEqual(flow.load(self.run / "controller/sessions.json"), {"leader": self.session})
        self.assertEqual(len((self.run / "controller/retries.jsonl").read_text().splitlines()), 2)

    def test_budget_is_finite(self):
        with self.assertRaises(recovery.TransportError):
            self.simulate(*(["network"] * 3))
        self.assertEqual(len(self.attempts), 3)

    def test_quota_after_tool_is_classified_without_retry_or_losing_session(self):
        with self.assertRaises(recovery.RoleFailure) as failed:
            self.simulate("quota")
        self.assertEqual(failed.exception.kind, "quota_exhausted")
        self.assertEqual(failed.exception.retry_hint, "Jan 6th, 2027 9:38 AM")
        self.assertEqual(len(self.attempts), 1)
        self.assertEqual(flow.load(self.run / "controller/sessions.json"), {"leader": self.session})

    def test_context_limit_drops_only_the_affected_session(self):
        sessions = self.run / "controller/sessions.json"
        sessions.parent.mkdir()
        other = str(uuid4())
        flow.save(sessions, dict(reviewer=other, leader=self.session))
        with self.assertRaises(recovery.RoleFailure) as failed:
            self.simulate("context")
        self.assertEqual(failed.exception.kind, "context_limit")
        self.assertEqual(flow.load(sessions), {"reviewer": other})
        self.assertEqual(len(self.attempts), 1)

    def test_legacy_failure_uses_only_the_matching_local_terminal_event(self):
        log = self.run / "controller/logs/003-review-a190484625"
        log.mkdir(parents=True)
        flow.save(log / "request.json", dict(round=3, attempt=1))
        state = dict(round=3, attempt=1, stage="review", status="error", error=f"CLI exit 1. See {log}")
        events = log / "events.jsonl"
        output = dict(type="item.completed", item=dict(type="command_execution",
                                                       aggregated_output="quota exceeded"))
        events.write_text(json.dumps(output))
        self.assertEqual(recovery.checkpoint_failure(self.run, state)["kind"], "cli")
        for message, category in [("HTTP 429", "rate_limit"), ("HTTP 403", "auth"),
                                  ("HTTP 429 quota exceeded", "quota_exhausted"),
                                  ("invalid model", "configuration"), ("disk quota exceeded", "io")]:
            error = dict(type="turn.failed", error=dict(message=message))
            events.write_text(json.dumps(output) + "\n" + json.dumps(error))
            self.assertEqual(recovery.checkpoint_failure(self.run, state)["kind"], category)
        self.assertIsNone(recovery.checkpoint_failure(self.run, dict(state, attempt=2)))
        self.assertIsNone(recovery.checkpoint_failure(self.run, dict(state, status="completed")))

    def test_ambiguous_session_stops(self):
        with self.assertRaisesRegex(ValueError, "ambiguous"):
            self.simulate("duplicate")
        self.assertEqual(len(self.attempts), 1)

    def test_no_automatic_retry_of_auth_side_effects_or_stale_answer(self):
        for event in ("job", "tool", "answer", "auth"):
            with self.subTest(event=event):
                self.attempts.clear()
                with self.assertRaises(RuntimeError):
                    self.simulate(event)
                self.assertEqual(len(self.attempts), 1)

    def test_non_cli_failures_keep_diagnostic_category(self):
        record = dict(role="developer", stage="develop", round=3, attempt=2)
        for exc, expected in [(KeyboardInterrupt(), "interrupted"), (TimeoutError(), "timeout"),
                              (ValueError(), "validation"), (OSError(), "io"), (RuntimeError(), "controller")]:
            self.assertEqual(recovery.failure_details(exc, record), dict(record, kind=expected))

    def test_stderr_fallback_checks_the_last_error_only(self):
        log = self.run
        (log / "call/channel").mkdir(parents=True)
        (log / "events.jsonl").touch()
        for message, retry in [("HTTP 429", True), ("HTTP 429 quota exceeded", False),
                               ("HTTP 502\ninvalid model", False), ("connection reset by peer", True),
                               ("Out of memory", False), ("unrecognized failure", False)]:
            (log / "stderr.log").write_text(message)
            self.assertEqual(recovery.transient(log), retry)
