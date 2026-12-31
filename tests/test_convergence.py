"""Scripted roles, real Git workspaces and actual isolated Python check commands."""
from contextlib import redirect_stdout
import io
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
import rsi
import verification


def finding(key="F", root="order"):
    return dict(id=key, severity="P1", blocking=True, origin="existing", root_cause=root,
                issue="counterexample", location="value", evidence="inspect value",
                suggestion="guard the input", reproducer="run with a different input order")


def decision(key="F", action="fix", merge="-"):
    return dict(id=key, action=action, reason="fix the guard", requirement_ids=["R"], merge_into=merge)


def review(new=True, previous=(), passed=True, shared=False):
    return dict(report="checked", scope_changed=shared, findings=[finding()] if new else [],
                rechecks=[dict(id=k, passed=passed, evidence="read branch") for k in previous])


def decide(action, new=True, previous=(), passed=True):
    return dict(action=action, summary="next action", decisions=[decision()] if new else [],
                resolutions=[dict(id=k, verified=passed, reason="tested", test_ids=["unit"]) for k in previous],
                acceptance_review=dict(objective_covered=True, summary="checked evidence",
                                       checks=[dict(id="R", passed=action == "complete", evidence="unit.log")]))


def init(**policy):
    state = dict(round=1, attempt=1, registry=[dict(id="R")])
    convergence.initialize(state, policy)
    convergence.set_scope(state, ["value"])
    return state


TESTS = {"unit": {"assertions": [{"id": "R", "passed": True}]}}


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

    def test_merge_preserves_reproducer_and_shared_change_escalates(self):
        state = init(public_paths=["value"])
        r = review()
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
        opts = rsi.runtime_options(args("task.json", "--design-review", "--max-attempts", "2",
                                        "--public-path", "src/*", "--reset-every", "3", "--budget-minutes", "5"))
        cfg = opts["policy"]
        self.assertTrue(cfg["design_review"])
        self.assertEqual(cfg["budget_seconds"], 300)
        self.assertEqual(cfg["public_paths"], ["src/*"])
        self.assertEqual(opts, rsi.runtime_options(args("--resume", "x"), opts))
        for extra in [["--max-attempts", "3"], ["--budget-minutes", "1"]]:
            with self.assertRaises(ValueError):
                rsi.runtime_options(args("--resume", "x", *extra), opts)
        self.assertEqual(rsi.runtime_options(args("task.json"))["policy"], convergence.DEFAULTS)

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
            self.assertEqual(stats["latest_session_tokens"]["input_tokens"], 140)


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

    def test_default_flow_local_repair_and_full_release(self):
        self.assertEqual(self.start(), 0)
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
        self.assertEqual(len((self.out / "controller/metrics.jsonl").read_text().splitlines()), len(self.calls))
        self.assertEqual((self.out / "final/project/value").read_text(), "2")

    def test_round_limit_records_open_issue_and_resume(self):
        self.assertEqual(self.start(max_attempts=1), 1)
        self.assertEqual(flow.load(self.state)["status"], "round_limit")
        self.assertFalse((self.out / "final").exists())
        self.assertEqual(flow.resume(self.out, self.ask, 2), 0)
        self.assertEqual(self.modes, ["full", "full"])
        self.assertEqual(flow.load(self.state)["round"], 2)

    def test_budget_stop_does_not_publish(self):
        with patch("metrics.time.monotonic", side_effect=[0.0, 1.1]):
            self.assertEqual(self.start(budget_seconds=1), 1)
        self.assertEqual(self.calls, ["analyze"])
        self.assertEqual(flow.load(self.state)["status"], "budget_limit")
        self.assertFalse((self.out / "final").exists())

    def test_returning_to_design_review_drops_the_old_candidate(self):
        self.assertEqual(self.start(public_paths=["value"]), 1)
        self.assertEqual(flow.load(self.state)["stage"], "design")
        self.assertTrue((self.out / "agents/reviewer/inbox/delivery/acceptance").is_dir())
        self.assertEqual(flow.resume(self.out, self.ask, 2), 0)
        self.assertIn("design_review", self.calls)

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
