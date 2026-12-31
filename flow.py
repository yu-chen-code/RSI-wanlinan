"""Persistent Leader -> Developer -> Reviewer -> Leader workflow."""
import errno
import json
import os
from pathlib import Path, PurePosixPath
import shutil
import stat
import subprocess
from uuid import uuid4

import convergence
import metrics
import verification


def obj(**fields):
    return dict(type="object", properties=fields, required=list(fields), additionalProperties=False)


def many(item):
    return dict(type="array", items=item)


STR, BOOL = dict(type="string"), dict(type="boolean")
REQ = obj(id=STR, description=STR, acceptance_criteria=many(STR), sources=many(STR))
PLAN = dict(requirements=many(REQ), constraints=many(STR))
CHECK = obj(id=STR, passed=BOOL, script=STR, evidence=STR, detail=STR)
ACCEPTANCE_REVIEW = obj(objective_covered=BOOL, summary=STR, checks=many(obj(id=STR, passed=BOOL, evidence=STR)))
FINDING = obj(id=STR, location=STR, issue=STR, evidence=STR, suggestion=STR)
BLOCKER = obj(kind=dict(type="string", enum=["implementation", "resource", "information"]),
              detail=STR, evidence=STR, next_step=STR)
SCHEMAS = {
    "analyze": obj(**PLAN),
    "develop": obj(status=dict(type="string", enum=["passed", "blocked"]), report=STR, checks=many(CHECK)),
    "triage": obj(action=dict(type="string", enum=["continue", "pause"]), summary=STR,
                  blockers=many(BLOCKER), **PLAN),
    "review": obj(report=STR, findings=many(FINDING)),
    "decide": obj(completed=BOOL, summary=STR, acceptance_review=ACCEPTANCE_REVIEW,
                  decisions=many(obj(id=STR, accept=BOOL, reason=STR)), **PLAN),
}
ROLES = dict(analyze="leader", develop="developer", triage="leader", review="reviewer", decide="leader",
             design="developer", design_review="reviewer", plan="leader")


def choice(*values):
    return dict(type="string", enum=list(values))


ADAPTIVE = {
    **SCHEMAS,
    "design": obj(approach=STR, interfaces=many(STR), unsupported=many(STR), tests=many(STR)),
    "design_review": obj(risks=many(STR), counterexamples=many(STR), recommendation=STR),
    "plan": obj(strategy=choice("proceed", "redesign", "restrict", "revert", "split", "pause"),
                guidance=STR, public_paths=many(STR)),
    "develop": obj(status=choice("passed", "blocked"), report=STR),
    "review": obj(report=STR, scope_changed=BOOL,
                  findings=many(obj(**FINDING["properties"], severity=choice("P0", "P1", "P2", "P3"),
                                    blocking=BOOL, root_cause=STR, origin=choice("existing", "new", "regression"),
                                    reproducer=STR)),
                  rechecks=many(obj(id=STR, passed=BOOL, evidence=STR))),
    "decide": obj(action=choice("complete", "repair", "revise", "redesign"), summary=STR,
                  acceptance_review=ACCEPTANCE_REVIEW,
                  decisions=many(obj(id=STR, action=choice("fix", "reject", "defer", "merge", "restrict", "revert"),
                                     reason=STR, requirement_ids=many(STR), merge_into=STR)),
                  resolutions=many(obj(id=STR, verified=BOOL, test_ids=many(STR), reason=STR))),
}


def validate(value, schema, key="response"):
    kind = schema["type"]
    if kind == "object" and type(value) is dict and value.keys() == schema["properties"].keys():
        for k, spec in schema["properties"].items():
            validate(value[k], spec, f"{key}.{k}")
    elif kind == "array" and type(value) is list:
        for i, child in enumerate(value):
            validate(child, schema["items"], f"{key}[{i}]")
    elif kind == "string" and type(value) is str and value.strip() and value in schema.get("enum", [value]):
        return
    elif kind == "boolean" and type(value) is bool:
        return
    else:
        raise ValueError(f"Invalid {key}, expected {kind}")


def ids(rows):
    keys = {r["id"] for r in rows}
    if len(keys) != len(rows) or any(k != k.strip() for k in keys):
        raise ValueError("Duplicate or invalid ID")
    return keys


def load(path):
    return json.loads(path.read_text(encoding="utf-8"))


def save(path, value):
    tmp = path.with_name("." + uuid4().hex)
    tmp.write_text(json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def git(repo, *args):
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_TERMINAL_PROMPT="0")
    return subprocess.check_output(
        ["git", "-c", "core.hooksPath=" + os.devnull, "-c", "core.fsmonitor=false",
         "-c", "core.untrackedCache=false", *args], cwd=repo, env=env)


def check_directory(path):
    mode = path.lstat().st_mode
    if not stat.S_ISDIR(mode) or getattr(path, "is_junction", lambda: False)():
        raise ValueError(f"Invalid directory: {path}")


def check_tree(path, *, project=False):
    """Reject links and special files before staging or copying a role's output."""
    check_directory(path)
    for item in path.iterdir():
        info = item.lstat()
        if item.name.lower() == ".git":
            if not project or not stat.S_ISDIR(info.st_mode) or getattr(item, "is_junction", lambda: False)():
                raise ValueError(f"Unexpected Git metadata: {item}")
        elif stat.S_ISDIR(info.st_mode):
            check_tree(item)
        elif not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError(f"Unsafe file: {item}")


def export_tree(repo, target):
    if any(row[:6] not in (b"100644", b"100755") for row in git(repo, "ls-files", "-s", "-z").split(b"\0") if row):
        raise ValueError("Only regular Git files are supported")
    target.mkdir()
    git(repo, "checkout-index", "--all", "--prefix=" + target.as_posix() + "/")


def verify_checks(answer, root, number, active):
    checks = answer["checks"]
    covered = ids(checks)
    if not covered <= active:
        raise ValueError("Unknown requirement ID")
    if answer["status"] == "blocked":
        return
    if covered != active or not all(row["passed"] for row in checks):
        raise ValueError("Passed requires a passing check for every active requirement")
    for row in checks:
        for key, prefix in (("script", "acceptance/scripts"), ("evidence", f"experiments/{number}")):
            value = row[key]
            path = PurePosixPath(value)
            if ("\\" in value or ":" in value or ".." in path.parts or not path.is_relative_to(prefix)
                    or not (root / path).is_file() or not (root / path).stat().st_size):
                raise ValueError(f"Missing or invalid {key} for {row['id']}")


def snapshot(dev, folder, number, base, answer, active, *, state=None, request=None):
    repo = dev / "workspace/project"
    evidence = dev / "experiments" / number
    check_directory(dev / "workspace")
    check_directory(dev / "experiments")
    check_tree(repo, project=True)
    check_tree(dev / "acceptance")
    check_tree(evidence)
    adaptive = state is not None
    passed = answer["status"] == "passed"
    if adaptive:
        answer["checks"] = verification.collect(dev, request, active) if passed else []
    verify_checks(answer, dev, number, active)
    if not (repo / ".git").is_dir() or git(repo, "rev-parse", "HEAD").decode().strip() != base:
        raise ValueError("Developer changed the Git baseline")
    git(repo, "add", "-A")
    export_tree(repo, folder / "project")
    patch = git(repo, "diff", "--cached", "--binary", "--full-index", "--no-ext-diff",
                "--no-textconv", "--no-renames", base, "--")
    (folder / "candidate.patch").write_bytes(patch)
    if adaptive and passed:
        previous = state.get("tree", base)
        opts = ("diff", "--cached", "--no-ext-diff", "--no-textconv", "--no-renames")
        delta = git(repo, *opts, "--binary", "--full-index", previous, "--")
        (folder / "incremental.patch").write_bytes(delta)
        paths = git(repo, *opts, "--name-only", "-z", previous, "--")
        convergence.set_scope(state, [os.fsdecode(p) for p in paths.split(b"\0") if p])
        state["tree"] = git(repo, "write-tree").decode().strip()
    for sub in ("scripts", "configs"):
        shutil.copytree(dev / "acceptance" / sub, folder / "acceptance" / sub)
    if adaptive and passed:
        attempt = verification.output_dir(dev, request)
        shutil.copyfile(dev / "acceptance/plan.json", folder / "acceptance/plan.json")
        shutil.copytree(attempt, folder / "evidence" / attempt.name)
        verification.report(folder, request, answer)
    else:
        shutil.copytree(evidence, folder / "evidence")
    save(folder / "development.json", answer)


def accepted_findings(deliveries, current_round):
    """Carry forward only prior code findings accepted by Leader, scoped by round."""
    history = []
    for n in range(1, current_round):
        folder = deliveries / f"round-{n:03d}"
        decisions = load(folder / "decision.json")["decisions"]
        accepted = {row["id"] for row in decisions if row["accept"]}
        history.extend(dict(round=n, **row) for row in load(folder / "review.json")["findings"]
                       if row["id"] in accepted)
    return history


def schedule(state, answer, findings=None, *, extend=False):
    accepted = set()
    if findings is not None:
        audit = answer["acceptance_review"]
        if ids(audit["checks"]) != ids(state["registry"]):
            raise ValueError("Leader must review every active requirement, including regressions")
        passed = audit["objective_covered"] and all(c["passed"] for c in audit["checks"])
        if answer["completed"] and not passed:
            raise ValueError("Completion requires full objective coverage and passing Leader checks")
        if ids(answer["decisions"]) != ids(findings):
            raise ValueError("Every finding needs exactly one decision")
        accepted = {row["id"] for row in answer["decisions"] if row["accept"]}
    reqs = answer["requirements"]
    if ids(reqs) & ids(state["registry"]) or any(not row["acceptance_criteria"] for row in reqs):
        raise ValueError("New requirements need unique IDs and nonempty criteria")
    if {ref for row in reqs for ref in row["sources"]} != accepted:
        raise ValueError("Requirement sources must cover exactly the accepted findings")
    if bool(reqs) == answer.get("completed", False):
        raise ValueError("Completion requires no changes, otherwise provide next requirements")
    state["constraints"] = list(dict.fromkeys(state["constraints"] + answer["constraints"]))
    if extend:
        # Triage extends the current work. Only review can start a new round.
        state["requirements"].extend(reqs)
    else:
        state["regression"] = [r["id"] for r in state["registry"]]
        state["requirements"] = list(reqs)
    state["registry"].extend(reqs)


def apply_triage(state, answer):
    """Leader can pause only for external dependencies, or extend the current task."""
    if not answer["blockers"]:
        raise ValueError("Leader must identify the blocking issues and cite evidence")
    if answer["action"] == "pause":
        if (answer["requirements"] or answer["constraints"]
                or any(row["kind"] == "implementation" for row in answer["blockers"])):
            raise ValueError("Only outstanding resource or information needs can justify a pause")
        state["status"] = "paused"
    elif "policy" in state:
        state["constraints"] = list(dict.fromkeys(state["constraints"] + answer["constraints"]))
    else:
        schedule(state, answer, extend=True)
    state["previous_result"]["triage"] = answer
    state["attempt"] += 1
    state["stage"] = "develop"


def start(source, task, out, rounds, resources, ask, *, runtime=None):
    source, out = Path(source).resolve(), Path(out).resolve()
    if rounds < 1 or any(out.iterdir()):
        raise ValueError("Use a positive round limit and an empty output directory")
    validate(task, obj(requirement=STR))
    (out / "controller").mkdir(mode=0o700)
    if runtime is not None:
        save(out / "controller/runtime.json", runtime)
    (out / "deliveries").mkdir()
    public = out / "public"
    public.mkdir()
    save(public / "objective.json", task)
    save(public / "resources.json", resources)
    save(public / "requirements_registry.json", [])
    for role in set(ROLES.values()):
        root = out / "agents" / role
        root.mkdir(mode=0o700, parents=True)
        for name in ("inbox", "outbox", "memory", "public", "workspace"):
            (root / name).mkdir()
    dev = out / "agents/developer"
    for name in ("acceptance/scripts", "acceptance/configs", "experiments"):
        (dev / name).mkdir(parents=True)
    project = dev / "workspace/project"
    base = git(source, "rev-parse", "--verify", "HEAD").decode().strip()
    git(source, "clone", "-q", "--no-local", "--no-checkout", "--", str(source), str(project))
    git(project, "remote", "remove", "origin")
    git(project, "checkout", "-q", "--detach", base)
    export_tree(project, public / "baseline")
    state = dict(base=base, round=1, attempt=1, stage="analyze", status="ready",
                 registry=[], constraints=[], previous_result=None)
    if runtime and runtime.get("adaptive") is not None:
        convergence.initialize(state, runtime["adaptive"])
    save(out / "controller/state.json", state)
    return resume(out, ask, rounds)


def check_final(out, number):
    """A stopped export may have completed the atomic rename before saving state."""
    final = out / "final"
    check_directory(final)
    for name in ("project", "acceptance", "acceptance/scripts", "acceptance/configs",
                 "evidence", "review_history", f"review_history/{number}"):
        check_directory(final / name)
    for name in ("accepted.patch", "summary.md", f"review_history/{number}/decision.json"):
        if not stat.S_ISREG((final / name).lstat().st_mode):
            raise ValueError("Invalid final export")
    decision = load(final / "review_history" / number / "decision.json")
    if (decision.get("completed") is not True
            or decision != load(out / "deliveries" / number / "decision.json")
            or (final / "summary.md").read_text(encoding="utf-8").strip() != decision["summary"].strip()):
        raise ValueError("Final export does not match the Leader decision")


def _publish(out, folder, summary):
    final = out / "final"
    if final.exists():
        check_final(out, folder.name)
        return
    tmp = out / "controller" / uuid4().hex
    tmp.mkdir()
    for item in ("project", "acceptance", "evidence"):
        shutil.copytree(folder / item, tmp / item)
    shutil.copyfile(folder / "candidate.patch", tmp / "accepted.patch")
    for item in sorted((out / "deliveries").glob("round-*")):
        history = tmp / "review_history" / item.name
        history.mkdir(parents=True)
        for path in item.glob("*.json"):
            shutil.copyfile(path, history / path.name)
        for attempt in sorted((out / "blockers" / item.name).glob("attempt-*")):
            (history / attempt.name).mkdir()
            for path in attempt.glob("*.json"):
                shutil.copyfile(path, history / attempt.name / path.name)
        for attempt in sorted((out / "attempts" / item.name).glob("attempt-*")):
            target = history / "revisions" / attempt.name
            target.mkdir(parents=True)
            for path in attempt.glob("*.json"):
                shutil.copyfile(path, target / path.name)
    for name in ("findings.json", "metrics.jsonl"):
        if (out / "controller" / name).is_file():
            shutil.copyfile(out / "controller" / name, tmp / name)
    if (out / "designs").is_dir():
        shutil.copytree(out / "designs", tmp / "review_history/designs")
    (tmp / "summary.md").write_text(summary + "\n", encoding="utf-8")
    tmp.rename(final)


def prepare_revision(out, folder, state):
    """Keep reviewed attempts separate from partial writes during crash recovery."""
    if folder.exists():
        if "policy" in state and (folder / "decision.json").is_file():
            old = load(folder / "requirements.json")["attempt"]
            archive = out / "attempts" / folder.name / f"attempt-{old:03d}"
            archive.parent.mkdir(parents=True, exist_ok=True)
        else:
            archive = out / "controller" / f"{folder.name}-{uuid4().hex}"
        folder.rename(archive)
    folder.mkdir()


def adaptive_request(state, stage, request):
    request.update(adaptive=True, attempt=state["attempt"])
    interval = state["policy"]["reset_every"]
    if interval:
        request["context_window"] = (state["round"] - 1) // interval
    if stage == "review":
        request.update(convergence.review_request(state))
    elif stage == "design_review":
        request["proposal"] = state["proposal"]
    elif stage == "plan":
        request.update(work=convergence.work(state), proposal=state["proposal"], critique=state["critique"])
    elif stage in ("develop", "design", "decide"):
        request["work"] = convergence.work(state)
        if stage == "decide":
            request.update(mode=state["mode"], revision=state["revision"], shared_changes=state["shared_changes"])
        if stage == "develop":
            request["previous_result"] = state["previous_result"]
            request["mode"] = state["dispatch"]


def resume(out, ask, rounds):
    out = Path(out).resolve()
    path = out / "controller/state.json"
    public, deliveries = out / "public", out / "deliveries"
    state = load(path)
    adaptive = isinstance(state, dict) and "policy" in state
    schemas = ADAPTIVE if adaptive else SCHEMAS
    statuses = {"ready", "running", "blocked", "paused", "error", "round_limit", "budget_limit", "completed"}
    if (rounds < 1 or not isinstance(state, dict) or state.get("stage") not in (*schemas, "export")
            or type(state.get("round")) is not int or state["round"] < 1
            or type(state.get("attempt", 1)) is not int or state.get("attempt", 1) < 1
            or state.get("status") not in statuses):
        raise ValueError("Invalid controller state or round limit")
    state.setdefault("attempt", 1)
    if state["status"] == "blocked":  # Upgrade an interrupted pre-triage run.
        state.update(stage="triage", status="ready")
        save(path, state)
    objective = load(public / "objective.json")["requirement"]
    while state["status"] != "completed":
        before = load(path)
        n, stage = state["round"], state["stage"]
        save(public / "requirements_registry.json", state["registry"])
        if adaptive:
            save(out / "controller/findings.json", state["findings"])
            budget = state["policy"]["budget_seconds"]
            if (stage != "export" and budget and state["spent"] >= budget and
                    not (state.get("pending") and
                         (out / "controller" / f"reply-{state['pending']}.json").is_file())):
                save(path, dict(state, status="budget_limit"))
                return 1
        if n > rounds:
            save(path, dict(state, status="round_limit"))
            return 1
        number = f"round-{n:03d}"
        folder = deliveries / number
        ticket = state.pop("pending", None) or uuid4().hex
        if not isinstance(ticket, str) or len(ticket) != 32 or not all(c in "0123456789abcdef" for c in ticket):
            raise ValueError("Invalid pending role call")
        try:
            save(path, dict(state, status="running", pending=ticket))
            state.pop("error", None)
            state["status"] = "ready"
            if stage == "export":
                _publish(out, folder, load(folder / "decision.json")["summary"])
                save(path, dict(state, status="completed"))
                return 0
            root = out / "agents" / ROLES[stage]
            inbox = root / "inbox"
            request = dict(round=n, objective=objective)
            if stage == "develop":
                prepare_revision(out, folder, state)
                (root / "experiments" / number).mkdir(exist_ok=True)
                request.update(requirements=state["requirements"], regression_requirements=state["regression"],
                               constraints=state["constraints"], previous_result=state["previous_result"])
            elif stage in ("triage", "review", "decide"):
                if stage == "triage":
                    # Preserve the complete interrupted snapshot even on a failed Leader call.
                    archive = out / "blockers" / number / f"attempt-{state['attempt']:03d}"
                    if not archive.exists():
                        archive.parent.mkdir(parents=True, exist_ok=True)
                        folder.rename(archive)
                    folder = archive
                    request.update(attempt=state["attempt"], development=load(folder / "development.json"))
                delivery = inbox / "delivery"
                if delivery.exists():
                    shutil.rmtree(delivery)
                request["delivery"] = "inbox/delivery/"
                if stage == "review":
                    # requirements.json can include the entire previous Developer report.
                    delivery.mkdir()
                    shutil.copytree(folder / "project", delivery / "project")
                    shutil.copyfile(folder / "candidate.patch", delivery / "candidate.patch")
                    if adaptive:
                        shutil.copyfile(folder / "incremental.patch", delivery / "incremental.patch")
                    else:
                        request["accepted_findings"] = accepted_findings(deliveries, n)
                else:
                    shutil.copytree(folder, delivery)
                    request.update(requirements=state["requirements"], constraints=state["constraints"],
                                   regression_requirements=state["regression"])
                if stage == "decide":
                    request["review"] = load(folder / "review.json")
            if adaptive:
                adaptive_request(state, stage, request)
            if stage == "develop":
                save(folder / "requirements.json", request)
            save(inbox / "request.json", request)
            # A disk interruption after a validated answer must not repeat the role
            # (in particular, a potentially expensive Developer training turn).
            receipt = out / "controller" / f"reply-{ticket}.json"
            if receipt.exists():
                record = load(receipt)
                if record["stage"] != stage or record["request"] != request:
                    raise ValueError("Pending reply does not match the current stage")
                answer = record["answer"]
            else:
                answer = metrics.invoke(ask, stage, root, load(inbox / "request.json"), schemas[stage], state, ticket)
            validate(answer, schemas[stage])
            if not receipt.exists():
                save(receipt, dict(stage=stage, request=request, answer=answer))
            if stage == "analyze":
                if adaptive and not answer["requirements"]:
                    raise ValueError("Adaptive mode requires acceptance criteria")
                schedule(state, answer)
                state["stage"] = "design" if adaptive and state["policy"]["design_review"] else "develop"
            elif stage in ("design", "design_review", "plan"):
                design_dir = out / "designs" / number
                design_dir.mkdir(exist_ok=True, parents=True)
                save(design_dir / (stage + ".json"), answer)
                if stage == "design":
                    state.update(proposal=answer, stage="design_review")
                elif stage == "design_review":
                    state.update(critique=answer, stage="plan")
                elif answer["strategy"] == "pause":
                    state.update(status="paused", direction=answer["guidance"])
                else:
                    state["policy"]["public_paths"] = sorted(set(
                        state["policy"]["public_paths"] + answer["public_paths"]))
                    state.update(stage="develop", design=answer, root_streak={}, failure_streak={}, last_blockers=0)
                    state.pop("proposal")
                    state.pop("critique")
            elif stage == "develop":
                snapshot(root, folder, number, state["base"], answer, ids(state["registry"]),
                         state=state if adaptive else None, request=request)
                previous = dict(round=n, workspace="workspace/project/", **answer)
                if adaptive:
                    previous.pop("checks")
                state["previous_result"] = previous
                state["stage"] = "triage" if answer["status"] == "blocked" else "review"
            elif stage == "triage":
                if adaptive and answer["requirements"]:
                    raise ValueError("Triage must preserve the product requirements")
                apply_triage(state, answer)
                if adaptive:
                    state["direction"] = answer["summary"]
                    if state["attempt"] > state["policy"]["max_attempts"]:
                        state.update(round=n + 1, attempt=1, stage="design", dispatch="redesign",
                                     reasons=["blocked_attempt_limit"])
                save(folder / "triage.json", answer)
            elif stage == "review":
                ids(answer["findings"])
                if adaptive and not convergence.review_complete(state, answer):
                    save(folder / "incremental-review.json", answer)
                else:
                    save(folder / "review.json", answer)
                    state["stage"] = "decide"
            elif adaptive:
                results = load(folder / "evidence" / f"attempt-{state['attempt']:03d}" / "results.json")
                convergence.decide(state, request["review"], answer, results["checks"])
                if state["stage"] == "review":
                    # Even a rejected false positive must not bypass the full release review.
                    save(folder / "incremental-review.json", request["review"])
                    save(folder / "incremental-decision.json", answer)
                else:
                    save(folder / "decision.json", dict(answer, completed=state["stage"] == "export",
                                                        outcome=convergence.status(state)))
            else:
                schedule(state, answer, request["review"]["findings"])
                save(folder / "decision.json", answer)
                state["stage"] = "export" if answer["completed"] else "develop"
                if not answer["completed"]:
                    state["round"] += 1
                    state["attempt"] = 1
            save(path, state)
            if state["status"] == "paused":
                return 1
        except (Exception, KeyboardInterrupt) as exc:
            # Rejected outputs must be corrected by the role on an explicit resume.
            if adaptive:
                before.update(spent=state["spent"], attempt_seconds=state.get("attempt_seconds", 0))
            before.pop("pending", None)
            if isinstance(exc, KeyboardInterrupt) or (isinstance(exc, OSError) and exc.errno in {
                    errno.ENOSPC, getattr(errno, "EDQUOT", errno.ENOSPC), errno.EIO, errno.EINTR}):
                before["pending"] = ticket
            save(path, dict(before, status="error", error=str(exc) or type(exc).__name__))
            raise
    return 0
