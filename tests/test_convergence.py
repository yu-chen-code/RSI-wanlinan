"""Scripted roles, real Git workspaces and actual isolated Python check commands."""
from contextlib import redirect_stdout
import io
from itertools import count
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import convergence
import flow
import metrics
import recovery
import rsi
import verification


def finding(key="F", root="order"):
    return dict(id=key, severity="P1", blocking=True, origin="existing", root_cause=root,
                issue="counterexample", location="value", evidence="inspect value",
                suggestion="guard the input", reproducer="run with a different input order")


def assessment(scope="target", impact="requirement_gap", severity="P1", blocking=True, evidence="value:1"):
    return dict(scope=scope, impact=impact, severity=severity, blocking=blocking, evidence=evidence)


def decision(key="F", action="fix", merge="-"):
    rating = assessment(impact="refuted", severity="none", blocking=False) if action == "reject" else assessment()
    return dict(id=key, action=action, reason="fix the guard", requirement_ids=["R"], merge_into=merge,
                assessment=rating)


def review(new=True, previous=(), passed=True, shared=False):
    return dict(report="checked", scope_changed=shared, findings=[finding()] if new else [],
                rechecks=[dict(id=k, passed=passed, evidence="read branch") for k in previous])


def decide(action, new=True, previous=(), passed=True):
    return dict(action=action, summary="next action", decisions=[decision()] if new else [],
                resolutions=[dict(id=k, verified=passed, reason="tested", test_ids=["unit"], reconsider=None)
                             for k in previous],
                acceptance_review=dict(objective_covered=True, summary="checked evidence",
                                       checks=[dict(id="R", passed=action == "complete", evidence="unit.log")]))


def init(**policy):
    state = dict(round=1, attempt=1, registry=[dict(id="R")])
    convergence.initialize(state, policy)
    convergence.set_scope(state, ["value"])
    return state


TESTS = {"unit": {"assertions": [{"id": "R", "passed": True}]}}


class LeaderDecisions(unittest.TestCase):
    def test_safe_refusal_of_another_model_does_not_force_support(self):
        for action, status in [("reject", "rejected"), ("defer", "deferred")]:
            with self.subTest(action=action):
                state, report, answer = init(), review(), decide("complete")
                report["findings"][0].update(issue="Cache miss for a different hidden_size, vocab_size or head count")
                answer["decisions"][0].update(
                    action=action, reason="R requires reuse within one model. Revisit for multi-model support.",
                    assessment=assessment("outside", "hardening", "P3", False, "loader:42 checks shapes before load"))
                convergence.decide(state, report, flow.validate_reply("decide", answer), TESTS)
                row, = state["findings"]
                self.assertEqual((row["severity"], row["blocking"]), ("P1", True))
                self.assertEqual((row["assessment"]["severity"], convergence.is_blocking(row)), ("P3", False))
                self.assertEqual((state["stage"], row["status"]), ("export", status))
                self.assertFalse(convergence.work(state)["findings"])

    def test_silent_gradient_error_overrides_advisory_rating(self):
        state, report, answer = init(), review(), decide("repair")
        report["findings"][0].update(severity="P3", blocking=False, issue="Stale graph after TP change")
        answer["decisions"][0].update(
            reason="Invalidate the cached graph before the next step",
            assessment=assessment("variation", "silent_error", "P0", True, "TP=2, recompute on, seq=4096: wrong dW"))
        convergence.decide(state, report, answer, TESTS)
        self.assertEqual(state["last_blockers"], 1)
        history, = convergence.review_request(state)["accepted_findings"]
        self.assertEqual(history["severity"], "P3")
        self.assertNotIn("assessment", history)
        self.assertEqual(convergence.work(state)["findings"][0]["id"], "v1/F")

    def test_nonblocking_ruling_does_not_trigger_a_blocker_plateau(self):
        state, answer = init(), decide("repair")
        state["last_blockers"] = 1
        answer["decisions"][0].update(
            assessment=assessment("variation", "hardening", "P2", False, "seq=4096 safely recompiles"))
        convergence.decide(state, review(), answer, TESTS)
        self.assertEqual((state["last_blockers"], state["stage"]), (0, "develop"))
        self.assertNotIn("blockers_not_reduced", state["reasons"])

    def test_bad_downgrades_fail_closed(self):
        for rating in [
            assessment("outside", "hardening", "P2", False, "-"),
            assessment("outside", "hardening", "P1", False),
            assessment("unknown", "hardening", "P2", False),
            assessment("target", "requirement_gap", "P2", False, "4 layers skipped the required PP boundary"),
            assessment("target", "requirement_gap", "P1", True, "R requires two model sizes"),
            assessment("variation", "silent_error", "P2", True),
            assessment("outside", "silent_error", "P0", True),
        ]:
            with self.subTest(rating=rating), self.assertRaises(ValueError):
                convergence.check_assessment("defer", rating)
        with self.assertRaises(ValueError):
            convergence.check_assessment("reject", assessment("variation", "hardening", "P2", False))

    def test_deferred_advice_cannot_replace_a_missing_full_scale_check(self):
        answer = decide("complete")
        answer["acceptance_review"]["checks"][0].update(passed=False, evidence="OOM: tested 4 of 32 layers only")
        answer["decisions"][0].update(action="defer", assessment=assessment("target", "hardening", "P2", False))
        with self.assertRaisesRegex(ValueError, "Completion requires"):
            convergence.decide(init(), review(), answer, TESTS)

    def test_merged_silent_error_requires_real_verification(self):
        state, report, answer = init(), review(), decide("repair")
        report["findings"].append(finding("G"))
        answer["decisions"].append(dict(decision("G", "merge", "v1/F"),
                                        assessment=assessment("variation", "silent_error", "P0")))
        convergence.decide(state, report, answer, TESTS)
        self.assertEqual(state["findings"][0]["assessment"]["severity"], "P0")
        ids = ["v1/F"]
        retry = decide("complete", False, ids, False)
        retry["resolutions"][0].update(test_ids=[], reconsider=dict(
            action="reject", **assessment("outside", "hardening", "P3", False)))
        with self.assertRaisesRegex(ValueError, "silent training error"):
            convergence.settle_history(state, review(False, ids, False), retry, TESTS)
        convergence.settle_history(state, review(False, ids), decide("complete", False, ids), TESTS)
        self.assertEqual(state["findings"][0]["status"], "verified")

    def test_reconsideration_is_not_a_fix(self):
        state, ids = init(), ["v1/F"]
        convergence.decide(state, review(), decide("repair"), TESTS)
        convergence.set_scope(state, ["value"])
        response = decide("complete", False, ids)
        result, = response["resolutions"]
        result["reconsider"] = dict(action="reject", **assessment("target", "refuted", "none", False,
                                                                 "loader:73 ignores the stale graph"))
        for verified, tests in [(True, []), (False, ["unit"])]:
            result.update(verified=verified, test_ids=tests)
            with self.assertRaisesRegex(ValueError, "cannot claim"):
                convergence.settle_history(state, review(False, ids, False), response, TESTS)
        result.update(test_ids=[])
        with self.assertRaisesRegex(ValueError, "cannot claim"):
            convergence.settle_history(state, review(False, ids), response, TESTS)
        convergence.decide(state, review(False, ids, False), response, TESTS)
        row, = state["findings"]
        self.assertEqual((row["status"], row["reconsidered_revision"]), ("rejected", 2))
        self.assertNotIn("resolved_revision", row)
        self.assertNotIn("test_ids", row)
        self.assertEqual(state["mode"], "final")

    def test_only_legacy_receipts_can_omit_assessments(self):
        stale = decide("repair", previous=["v1/F"])
        del stale["decisions"][0]["assessment"]
        del stale["resolutions"][0]["reconsider"]
        with self.assertRaises(ValueError):
            flow.validate_reply("decide", stale)
        self.assertEqual(flow.validate_reply("decide", stale, replay=True), stale)
        stale["decisions"][0]["action"] = "defer"
        with self.assertRaisesRegex(ValueError, "without a Leader assessment"):
            convergence.record(init(), review(), stale)


class Decisions(unittest.TestCase):
    def test_repeated_root_forces_a_design_review_even_when_previous_case_closed(self):
        state = init()
        convergence.decide(state, review(), decide("repair"), TESTS)
        self.assertEqual((state["round"], state["attempt"]), (1, 2))
        convergence.set_scope(state, ["value"])
        self.assertEqual(state["mode"], "incremental")
        keys = ["v1/F"]
        convergence.decide(state, review(True, keys), decide("repair", True, keys), TESTS)
        self.assertEqual(state["stage"], "design")
        self.assertIn("root:order", state["reasons"])
        self.assertEqual([f["status"] for f in state["findings"]], ["verified", "open"])
        self.assertEqual(len(state["registry"]), 1)

    def test_attempt_and_time_limits(self):
        for opts in [dict(max_attempts=1), dict(fix_timeout=1)]:
            state = init(**opts)
            state["dispatch"] = "repair"
            state["attempt_seconds"] = 2
            convergence.decide(state, review(), decide("repair"), TESTS)
            self.assertEqual(state["round"], 2)
            self.assertEqual(state["attempt"], 1)

    def test_critical_cannot_be_deferred_or_silently_accepted(self):
        for action in ("defer", "fix"):
            answer = decide("complete")
            answer["decisions"][0]["action"] = action
            with self.assertRaises(ValueError):
                convergence.decide(init(), review(), answer, TESTS)
        missing = decide("complete", False)
        missing["acceptance_review"]["checks"].clear()
        with self.assertRaises(ValueError):
            convergence.decide(init(), review(False), missing, TESTS)

    def test_merge_preserves_reproducer_and_confirmed_scope_change_escalates(self):
        state = init(public_paths=["value"])
        r = review(shared=True)
        r["findings"].append(dict(finding("G"), reproducer="other trigger"))
        a = decide("repair")
        a["decisions"].append(decision("G", "merge", "v1/F"))
        convergence.decide(state, r, a, TESTS)
        self.assertEqual(state["stage"], "design")
        self.assertIn("shared_impact", state["reasons"])
        self.assertEqual(len(convergence.open_items(state)), 1)
        self.assertIn("other trigger", convergence.work(state)["findings"][0]["reproduce"])

    def test_no_partial_or_unverified_release(self):
        for invalid in ("review", "test"):
            state = init()
            convergence.decide(state, review(), decide("repair"), TESTS)
            convergence.set_scope(state, ["value"])
            state["mode"] = "full"
            ids = ["v1/F"]
            answer = decide("complete", False, ids)
            with self.assertRaises(ValueError):
                convergence.decide(state, review(False, ids, passed=invalid != "review"), answer,
                                   {} if invalid == "test" else TESTS)

    def test_rejected_incremental_finding_still_needs_final_review(self):
        state = init()
        state["mode"] = "incremental"
        answer = decide("complete")
        answer["decisions"] = [decision(action="reject")]
        convergence.decide(state, review(), answer, TESTS)
        self.assertEqual((state["stage"], state["mode"]), ("review", "final"))
        self.assertEqual(state["findings"][0]["status"], "rejected")

    def test_profile_resume_and_cli_controls(self):
        def args(*argv):
            with patch.object(sys, "argv", ["rsi.py", *argv]):
                return rsi.arguments()
        opts = rsi.runtime_options(args("task.json", "--backend", "local", "--design-review", "--max-attempts", "2",
                                        "--public-path", "src/*", "--reset-every", "3", "--budget-minutes", "5"))
        cfg = opts["policy"]
        self.assertTrue(cfg["design_review"])
        self.assertEqual(cfg["budget_seconds"], 300)
        self.assertEqual(cfg["public_paths"], ["src/*"])
        self.assertEqual(opts, rsi.runtime_options(args("--resume", "x"), opts))
        for extra in [["--max-attempts", "3"], ["--budget-minutes", "1"]]:
            with self.assertRaises(ValueError):
                rsi.runtime_options(args("--resume", "x", *extra), opts)
        self.assertEqual(rsi.runtime_options(args("task.json", "--backend", "local"))["policy"], convergence.DEFAULTS)

    def test_accepted_history_must_be_rechecked_and_can_reopen(self):
        state = init()
        convergence.decide(state, review(), decide("repair"), TESTS)
        convergence.set_scope(state, ["value"])
        with self.assertRaisesRegex(ValueError, "rechecks"):
            convergence.review_complete(state, review(False))
        original = ["v1/F"]
        self.assertFalse(convergence.review_complete(state, review(False, original)))
        self.assertEqual(state["mode"], "final")
        convergence.decide(state, review(False, original), decide("complete", False, original), TESTS)
        self.assertEqual(state["findings"][0]["status"], "verified")
        convergence.settle_history(state, review(False, original, False),
                                   decide("repair", False, original, False), TESTS)
        self.assertEqual(state["findings"][0]["status"], "open")
        self.assertNotIn("test_ids", state["findings"][0])

    def test_context_windows_never_split_an_attempt(self):
        state = init(reset_every=2)
        state["previous_result"] = None
        for n, attempt, expected in [(1, 1, 0), (2, 2, 0), (3, 1, 1)]:
            state.update(round=n, attempt=attempt)
            request = {}
            flow.prepare_request(state, "develop", request)
            self.assertEqual(request["context_window"], expected)

    def test_telemetry_keeps_latest_cumulative_counter_without_raw_output(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)
            for tokens in [100, 140]:
                events = [
                    {"type": "item.completed", "item": {"type": "command_execution", "aggregated_output": "PRIVATE"}},
                    {"type": "turn.completed", "usage": {"input_tokens": tokens}},
                ]
                result = metrics.parse(map(json.dumps, events))
                metrics.log(path, dict(role="developer", seconds=1.5, **result))
            log = path / "metrics.jsonl"
            self.assertNotIn("PRIVATE", log.read_text())
            stats = metrics.summary(log)["developer"]
            self.assertEqual(stats["calls"], 2)
            self.assertEqual(stats["commands"], 2)
            self.assertEqual(stats["command_output_chars"], len("PRIVATE") * 2)
            self.assertEqual(stats["max_command_chars"], len("PRIVATE"))
            self.assertEqual(stats["latest_session_tokens"]["input_tokens"], 140)

    def test_timing_excludes_pause_gaps_and_nested_parallel_checks(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)
            metrics.log(path, dict(stage="setup", stage_seconds=2, started_at=0))
            checks = {key: dict(status="passed", seconds=4) for key in ("a", "b")}
            metrics.log(path, dict(stage="develop", role="developer", round=1, attempt=1, started_at=2,
                                   seconds=8, stage_seconds=10, verification=[
                                       dict(status="passed", seconds=5, checks=checks)]))
            metrics.log(path, dict(stage="review", role="reviewer", round=1, attempt=1, started_at=12,
                                   seconds=3, stage_seconds=4))
            metrics.log(path, dict(stage="develop", role="developer", round=2, attempt=1, started_at=3600,
                                   seconds=7, stage_seconds=8))
            metrics.log(path, dict(stage="export", stage_seconds=1, started_at=3608))
            data = metrics.timing(path / "metrics.jsonl")
            self.assertEqual([r["seconds"] for r in data["rounds"]], [14, 8])
            self.assertEqual(data["active_seconds"], 25)
            self.assertEqual(data["controller_seconds"], 7)
            self.assertEqual(data["roles"], {"developer": 15, "reviewer": 3})
            self.assertIn("验收 #1 passed  5.000s", metrics.render(data))

    def test_timing_reads_old_log_and_skips_a_partial_write(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)
            metrics.log(path, dict(stage="analyze", role="leader", round=1, seconds=12))
            log = path / "metrics.jsonl"
            with log.open("a") as stream:
                stream.write('{"stage": "develop"')
            data = metrics.timing(log)
            self.assertTrue(data["partial"])
            self.assertEqual(data["active_seconds"], 12)
            self.assertIn("旧记录", metrics.render(data))

    def test_only_timing_fields_from_this_call_cross_the_developer_boundary(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)
            event = dict(round=1, attempt=2, started_at=100, seconds=4, status="passed",
                         checks={"test": dict(status="passed", seconds=1.5, output="PRIVATE"),
                                 "not a check": dict(status="passed", seconds=3)}, script="PRIVATE")
            log = path / "metrics.jsonl"
            metrics.log(path, event)
            offset = log.stat().st_size
            metrics.log(path, dict(event, attempt=3))
            metrics.log(path, event)
            run, = metrics.verification_runs(log, offset, event)
            self.assertEqual(run["checks"], {"test": {"status": "passed", "seconds": 1.5}})
            self.assertNotIn("PRIVATE", json.dumps(run))


class Integration(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.repo = root / "source"
        self.out = root / "run"
        self.out.mkdir()
        self.repo.mkdir()
        (self.repo / "value").write_text("base")
        for argv in (["init", "-q"], ["add", "value"],
                     ["-c", "user.name=test", "-c", "user.email=test@example.org", "commit", "-qm", "base"]):
            subprocess.run(["git", *argv], cwd=self.repo, check=True)
        self.calls, self.modes = [], []
        self.state = self.out / "controller/state.json"
        self.found = True
        self.count = 0

    def ask(self, stage, root, req, schema):
        self.calls.append(stage)
        self.assertIs(schema, flow.SCHEMAS[stage])
        if stage == "analyze":
            return dict(requirements=[dict(id="R", description="change", acceptance_criteria=["check"], sources=[])],
                        constraints=["keep API"])
        if stage == "design":
            return dict(approach="minimal", interfaces=["value"], unsupported=[], tests=["unit"])
        if stage == "design_review":
            self.assertNotIn("work", req)
            self.assertFalse((root / "inbox/delivery").exists())
            return dict(risks=[], counterexamples=["reorder"], recommendation="proceed")
        if stage == "plan":
            self.assertFalse((root / "inbox/delivery").exists())
            return dict(strategy="proceed", guidance="check order", public_paths=[])
        if stage == "develop":
            self.count += 1
            if req["previous_result"]:
                self.assertNotIn("checks", req["previous_result"])
                self.assertEqual(req["work"]["findings"][0]["id"], "v1/F")
            (root / "workspace/project/value").write_text(str(self.count))
            (root / "acceptance/scripts/check.py").write_text(
                "from pathlib import Path\nassert Path('value').read_text().isdigit()\nprint('ok')\n")
            flow.save(root / "acceptance/plan.json", dict(version=1, checks=[
                dict(id="unit", script="check.py", assertions=[dict(requirement="R", line="ok")])]))
            with redirect_stdout(io.StringIO()):
                self.assertEqual(verification.run(root), 0)
            return dict(status="passed", report="developer-only" if self.count == 1 else None)
        delivery = root / "inbox/delivery"
        if stage == "review":
            self.modes.append(req["mode"])
            self.assertNotIn("developer-only", json.dumps(req))
            self.assertEqual({p.name for p in delivery.iterdir()},
                             {"project", "candidate.patch", "incremental.patch", "acceptance"})
            self.assertTrue((delivery / "acceptance/scripts/check.py").is_file())
            self.assertTrue((delivery / "acceptance/configs").is_dir())
            spec = flow.load(delivery / "acceptance/plan.json")["checks"][0]
            self.assertEqual(spec["assertions"], [{"requirement": "R", "line": "ok"}])
            if req["mode"] == "incremental":
                self.assertIn("-1", (delivery / "incremental.patch").read_text())
            return review(self.found, req["recheck_ids"])
        self.assertEqual(stage, "decide")
        self.assertNotIn("developer-only", json.dumps(req))
        self.assertNotIn("review", req)
        self.assertEqual(flow.load(root / req["review_path"])["report"], "checked")
        self.assertFalse((delivery / "requirements.json").exists())
        self.assertFalse((delivery / "evidence/self-test.md").exists())
        result = flow.load(root / req["development_path"])
        self.assertEqual(result, {"status": "passed", "report": "developer-only"} if self.count == 1
                         else {"status": "passed"})
        self.assertTrue((delivery / f"evidence/attempt-{req['attempt']:03d}/results.json").is_file())
        if self.found:
            self.found = False
            return decide("repair")
        return decide("complete", False, ["v1/F"])

    def start(self, **settings):
        return flow.start(self.repo, dict(requirement="modify"), self.out, 1, {}, self.ask,
                          runtime={"policy": settings} if settings else None)

    def test_failed_recheck_can_be_deferred_with_evidence_before_full_review(self):
        original = self.ask

        def scripted(stage, root, req, schema):
            if stage == "review":
                self.assertNotIn("disputed_rechecks", req)
                if req["mode"] == "incremental":
                    self.modes.append("incremental")
                    return review(False, req["recheck_ids"], passed=False)
                if req["mode"] == "final":
                    self.assertEqual(req["recheck_ids"], [])
                    self.assertNotIn("assessment", req["accepted_findings"][0])
            if stage == "decide" and req["mode"] == "incremental":
                dispute, = req["disputed_rechecks"]
                self.assertEqual(dispute["assessment"]["impact"], "requirement_gap")
                answer = decide("complete", False, [dispute["id"]], False)
                answer["resolutions"][0].update(
                    test_ids=[], reason="Another model can safely miss. Revisit when sharing across models.",
                    reconsider=dict(action="defer", **assessment("outside", "hardening", "P3", False,
                                                                 "R and value:1 limit reuse to this model")))
                return answer
            if stage == "decide" and req["mode"] == "final":
                return decide("complete", False)
            return original(stage, root, req, schema)

        self.ask = scripted
        self.assertEqual(self.start(), 0)
        self.assertEqual(self.count, 2)
        self.assertEqual(self.modes, ["full", "incremental", "final"])
        row, = flow.load(self.out / "final/findings.json")
        self.assertEqual((row["status"], row["last_recheck"]), ("deferred", "read branch"))
        self.assertNotIn("resolved_revision", row)

    def test_default_flow_local_repair_and_full_release(self):
        with redirect_stdout(io.StringIO()) as console:
            self.assertEqual(rsi.run_task(self.out, self.start), 0)
        for label in ("RSI 计时", "尝试 2", "审查/incremental", "审查/final", "验收 #1", "累计执行", "completed"):
            self.assertIn(label, console.getvalue())
        with redirect_stdout(io.StringIO()) as query:
            self.assertEqual(rsi.status(self.out, True), 0)
        report = json.loads(query.getvalue())
        timing = report["timing"]
        self.assertFalse(timing["partial"])
        self.assertEqual(report["role_metrics"]["reviewer"]["calls"], 3)
        self.assertEqual(set(timing["roles"]), {"leader", "developer", "reviewer"})
        self.assertAlmostEqual(timing["active_seconds"], timing["controller_seconds"] + sum(timing["roles"].values()))
        first, second = timing["rounds"][0]["attempts"]
        self.assertEqual([first["attempt"], second["attempt"]], [1, 2])
        for attempt in (first, second):
            self.assertAlmostEqual(attempt["seconds"], sum(s["seconds"] for s in attempt["stages"]))
            development, = [s for s in attempt["stages"] if s["stage"] == "develop"]
            run, = development["verification"]
            self.assertEqual(run["checks"]["unit"]["status"], "passed")
            self.assertGreaterEqual(run["checks"]["unit"]["started_at"], run["started_at"])
            self.assertLessEqual(run["seconds"], development["call_seconds"])
        self.assertNotIn("developer-only", query.getvalue())
        self.assertEqual((self.out / "controller/metrics.jsonl").read_bytes(),
                         (self.out / "final/metrics.jsonl").read_bytes())
        before = (self.out / "controller/metrics.jsonl").read_bytes()
        with redirect_stdout(io.StringIO()) as completed:
            self.assertEqual(rsi.execute(None, self.out), 0)
        self.assertIn("累计执行", completed.getvalue())
        self.assertEqual((self.out / "controller/metrics.jsonl").read_bytes(), before)
        self.assertEqual(self.calls, ["analyze", "develop", "review", "decide",
                                      "develop", "review", "review", "decide"])
        self.assertEqual(self.modes, ["full", "incremental", "final"])
        self.assertEqual(flow.load(self.state)["policy"], convergence.DEFAULTS)
        report = self.out / "final/evidence/self-test.md"
        self.assertIn("attempt-002/unit.log", report.read_text(encoding="utf-8"))
        self.assertNotIn("developer-only", report.read_text(encoding="utf-8"))
        self.assertEqual(list(self.out.rglob("self-test.md")), [report])

    def test_design_local_repair_and_full_release(self):
        self.assertEqual(self.start(design_review=True), 0)
        self.assertEqual(self.calls[:4], ["analyze", "design", "design_review", "plan"])
        self.assertEqual(self.modes, ["full", "incremental", "final"])
        self.assertEqual(flow.load(self.state)["attempt"], 2)
        self.assertEqual(len(flow.load(self.out / "public/requirements_registry.json")), 1)
        self.assertEqual(flow.load(self.out / "final/findings.json")[0]["status"], "verified")
        self.assertTrue((self.out / "final/review_history/round-001/revisions/attempt-001/decision.json").is_file())
        flow.check_final(self.out, "round-001")
        events = list(metrics.events(self.out / "controller/metrics.jsonl"))
        self.assertEqual([r["stage"] for r in events], ["setup", *self.calls, "export"])
        self.assertTrue(all(r["stage_seconds"] >= r["seconds"] for r in events))
        self.assertEqual((self.out / "final/project/value").read_text(), "2")

    def test_round_limit_records_open_issue_and_resume(self):
        self.assertEqual(self.start(max_attempts=1), 1)
        self.assertEqual(flow.load(self.state)["status"], "round_limit")
        self.assertFalse((self.out / "final").exists())
        self.assertEqual(flow.resume(self.out, self.ask, 2), 0)
        self.assertEqual(self.modes, ["full", "full"])
        self.assertEqual(flow.load(self.state)["round"], 2)
        timing = metrics.timing(self.out / "controller/metrics.jsonl")
        self.assertEqual([r["round"] for r in timing["rounds"]], [1, 2])
        self.assertAlmostEqual(timing["active_seconds"], timing["setup_seconds"] + timing["export_seconds"]
                               + sum(r["seconds"] for r in timing["rounds"]))

    def test_budget_stop_does_not_publish(self):
        with patch("metrics.time.perf_counter", side_effect=count(0, 1.1)):
            self.assertEqual(self.start(budget_seconds=1), 1)
        self.assertEqual(self.calls, ["analyze"])
        self.assertEqual(flow.load(self.state)["status"], "budget_limit")
        self.assertFalse((self.out / "final").exists())

    def test_returning_to_design_review_drops_the_old_candidate(self):
        original = self.ask

        def expanded(stage, root, request, schema):
            response = original(stage, root, request, schema)
            if stage == "review" and self.count == 1:
                response["scope_changed"] = True
            return response

        self.ask = expanded
        self.assertEqual(self.start(public_paths=["value"]), 1)
        self.assertEqual(flow.load(self.state)["stage"], "design")
        self.assertTrue((self.out / "agents/reviewer/inbox/delivery/acceptance").is_dir())
        self.assertEqual(flow.resume(self.out, self.ask, 2), 0)
        self.assertIn("design_review", self.calls)

    def test_shared_path_alone_allows_incremental_repair_then_final_review(self):
        self.assertEqual(self.start(public_paths=["*"]), 0)
        self.assertEqual(self.modes, ["full", "incremental", "final"])
        self.assertEqual(self.count, 2)
        self.assertNotIn("design", self.calls)
        self.assertEqual(flow.load(self.state)["shared_changes"], ["value"])

    def test_triage_keeps_existing_requirements(self):
        original = self.ask
        blocked = True

        def ask(stage, root, request, schema):
            nonlocal blocked
            if stage == "develop" and blocked:
                blocked = False
                return dict(status="blocked", report="missing baseline")
            if stage == "triage":
                return dict(summary="use local baseline", action="continue", constraints=[],
                            blockers=[dict(kind="implementation", detail="use local", evidence="log", next_step="fix")])
            if stage == "develop":
                self.assertEqual(request["attempt"], 2)
                self.assertIn("triage", request["previous_result"])
                request = dict(request, previous_result=None)
            return original(stage, root, request, schema)

        self.ask = ask
        self.assertEqual(self.start(max_attempts=2), 1)
        self.assertEqual(len(flow.load(self.state)["registry"]), 1)
        self.assertTrue((self.out / "blockers/round-001/attempt-001/triage.json").is_file())

    def test_quota_during_development_retains_uncommitted_work_and_attempt(self):
        original = self.ask
        seen = []

        def interrupted(stage, root, req, schema):
            if stage == "develop":
                path = root / "workspace/project/value"
                seen.append(req)
                if len(seen) == 1:
                    path.write_text("partially implemented")
                    raise recovery.RoleFailure("CLI exit 1", "quota_exhausted")
                if len(seen) == 2:
                    self.assertEqual(path.read_text(), "partially implemented")
                    self.assertEqual(req, seen[0])
            return original(stage, root, req, schema)

        self.ask = interrupted
        self.assertEqual(self.start(), 1)
        paused = flow.load(self.state)
        self.assertEqual((paused["status"], paused["stage"], paused["revision"]), ("paused", "develop", 0))
        self.assertEqual(paused["findings"], [])
        self.assertEqual(flow.resume(self.out, self.ask, 1), 0)
        self.assertEqual(self.calls.count("analyze"), 1)
        self.assertEqual([row["attempt"] for row in seen], [1, 1, 2])

    def test_quota_resume_continues_same_incremental_review_without_replaying_development(self):
        original = self.ask
        seen = []

        def interrupted(stage, root, req, schema):
            if stage == "review" and req["mode"] == "incremental":
                seen.append(req)
                if len(seen) == 1:
                    raise recovery.RoleFailure("CLI exit 1", "quota_exhausted", "Jan 6th, 2027 9:38 AM")
            return original(stage, root, req, schema)

        self.ask = interrupted
        self.assertEqual(self.start(), 1)
        paused = flow.load(self.state)
        self.assertEqual((paused["status"], paused["stage"], paused["mode"]), ("paused", "review", "incremental"))
        self.assertEqual((paused["round"], paused["attempt"], paused["revision"]), (1, 2, 2))
        self.assertEqual(paused["findings"][0]["status"], "open")
        self.assertFalse((self.out / "final").exists())
        with redirect_stdout(io.StringIO()) as buf:
            rsi.status(self.out, True)
        fields = json.loads(buf.getvalue())
        self.assertEqual(fields["failure"]["kind"], "quota_exhausted")
        self.assertEqual(fields["failure"]["role"], "reviewer")
        self.assertIn("--resume", fields["next_step"])
        self.assertEqual(flow.load(self.state), paused)
        self.assertEqual(flow.resume(self.out, self.ask, 1), 0)
        self.assertEqual(seen[0], seen[1])
        self.assertEqual(self.count, 2)
        done = flow.load(self.state)
        self.assertNotIn("failure", done)
        self.assertNotIn("error", done)
        self.assertEqual(done["revision"], 2)
        self.assertEqual(done["findings"][0]["status"], "verified")
        trace = metrics.timing(self.out / "final/metrics.jsonl")["rounds"][0]["attempts"][1]["stages"]
        self.assertEqual(trace[1]["status"], "paused")
        self.assertEqual(trace[1]["error_kind"], "quota_exhausted")
        self.assertEqual(trace[2]["mode"], "incremental")
        self.assertEqual(trace[3]["mode"], "final")

    def test_reviewed_revision_survives_interrupted_repair(self):
        original = self.ask
        seen = []

        def ask(stage, root, req, schema):
            if stage == "develop" and req["attempt"] == 2:
                seen.append(req)
                if len(seen) == 1:
                    raise KeyboardInterrupt()
            return original(stage, root, req, schema)

        self.ask = ask
        with self.assertRaises(KeyboardInterrupt):
            self.start()
        self.assertTrue((self.out / "attempts/round-001/attempt-001/review.json").is_file())
        self.assertEqual(flow.resume(self.out, self.ask, 1), 0)
        self.assertEqual(seen[0], seen[1])
        self.assertEqual(flow.load(self.state)["revision"], 2)
        stages = metrics.timing(self.out / "final/metrics.jsonl")["rounds"][0]["attempts"][1]["stages"]
        self.assertEqual([s["status"] for s in stages[:2]], ["interrupted", "passed"])
