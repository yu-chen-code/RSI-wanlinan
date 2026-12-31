"""No real SSH/network or model calls. The fake transport runs the actual worker in a temp directory."""
from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import zipfile

import agents
import doctor
import flow
import metrics
import remote
import remote_config
import rsi
import verification


class Case(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        env = patch.dict(os.environ, CODEX_HOME=str(self.base / "codex"))
        env.start()
        self.addCleanup(env.stop)
        home = patch("remote_config.Path.home", return_value=self.base)
        home.start()
        self.addCleanup(home.stop)

    def args(self, *args):
        with patch.object(sys, "argv", ["rsi", *map(str, args)]):
            return rsi.arguments()

    def options(self, *args):
        return rsi.runtime_options(self.args("task.json", *args))


class Options(Case):
    def test_prompt_installed_name_and_manual_target(self):
        directory = self.base / "codex/skills/remote_all"
        directory.mkdir(parents=True)
        skill = directory / "SKILL.md"
        skill.write_text("---\nname: remote\n---\nUse ssh example-host only when allocated.")
        self.assertEqual(remote_config.skills(), [skill])
        with patch("remote_config.interactive", return_value=True), redirect_stderr(io.StringIO()) as output, \
             patch("builtins.input", side_effect=["1", "chosen", "box", "", "/scratch", "npu"]), \
             patch("subprocess.Popen") as proc:
            options = self.options()
            proc.assert_not_called()
        self.assertIn("example-host", output.getvalue())
        self.assertEqual(options["backend"], "ssh")
        self.assertEqual(options["remote"], dict(host="chosen", container="box", skill=str(skill),
                                                  python="python3", workdir="/scratch", device="npu"))
        resources = rsi.environment(False, None, options["remote"])
        self.assertEqual(resources["device"], "npu")
        for private in ("chosen", "box", str(skill), "/scratch"):
            self.assertNotIn(private, str(resources))

    def test_skill_adapter_overrides_and_resume(self):
        directory = self.base / ".agents/skills/remote"
        directory.mkdir(parents=True)
        tool = directory / "adapter.py"
        tool.touch()
        skill = directory / "SKILL.md"
        skill.write_text('~~~rsi-remote\n{"tool":"adapter.py","host":"default","python":"python3"}\n~~~')
        with patch("builtins.input", side_effect=AssertionError):
            profile = self.options("--remote-skill", "remote", "--ssh-host", "selected")
            self.assertEqual(profile["remote"]["host"], "selected")
            self.assertEqual(profile["remote"]["tool"], str(tool))
            skill.write_text("Changed instructions")
            self.assertEqual(rsi.runtime_options(self.args("--resume", self.base), profile), profile)
            for changes in (["--backend", "local"], ["--ssh-host", "other"], ["--container", "other"]):
                with self.assertRaisesRegex(ValueError, "resume"):
                    rsi.runtime_options(self.args("--resume", self.base, *changes), profile)
        skill.write_text('~~~rsi-remote\n{"password":"forbidden"}\n~~~')
        with self.assertRaisesRegex(ValueError, "fields"):
            self.options("--remote-skill", directory)

    def test_non_tty_no_launch_or_silent_cpu_fallback(self):
        runs = self.base / "runs"
        with patch("remote_config.interactive", return_value=False), patch("doctor.check") as check, \
             patch("rsi.Codex") as codex:
            for flags in ([], ["--backend", "ssh"]):
                with self.assertRaisesRegex(ValueError, "--backend"):
                    rsi.execute(self.args("task.json", "--runs", runs, *flags))
            check.assert_not_called()
            codex.assert_not_called()
        self.assertFalse(runs.exists())
        proc = subprocess.run([sys.executable, "-B", "-X", "utf8", rsi.__file__, "task.json", "--runs", runs],
                              stdin=subprocess.DEVNULL, capture_output=True, timeout=10)
        self.assertEqual(proc.returncode, 2)
        self.assertIn(b"--backend", proc.stderr)
        self.assertNotIn(b"SKILL.md", proc.stderr)
        self.assertFalse(runs.exists())
        with patch("builtins.input", return_value="local"), patch("remote_config.interactive", return_value=True):
            self.assertEqual(self.options()["backend"], "local")

    def test_offline_doctor_and_bad_settings(self):
        with patch("doctor.check", return_value=[]), patch("remote_config.shutil.which", return_value="ssh"), \
             patch("subprocess.Popen") as proc, patch("builtins.input", side_effect=AssertionError), \
             redirect_stdout(io.StringIO()) as stream:
            self.assertEqual(rsi.execute(self.args("--doctor", "--ssh-host", "private-alias", "--json")), 0)
            proc.assert_not_called()
        self.assertNotIn("private-alias", stream.getvalue())
        self.assertEqual(json.loads(stream.getvalue())["backend"], "ssh")
        for args in (["--backend", "local"], ["--container", "-i"], ["--remote-workdir", "../tmp"],
                     ["--assets", self.base], ["--remote-python=-V"], ["--container", "box;bad"]):
            with self.subTest(args=args), self.assertRaises((ValueError, SystemExit)), redirect_stderr(io.StringIO()):
                self.options("--ssh-host", "target", *args)
        for alias in ("-oProxyCommand=bad", "target;bad", "x\ny", "alias with spaces"):
            with self.assertRaises(ValueError):
                self.options("--ssh-host=" + alias)

    def test_ssh_command_strict_and_quoted(self):
        path = "/scratch/a b'c"
        cfg = self.options("--ssh-host", "selected", "--container", "box",
                           "--remote-workdir", path, "--remote-python", "/opt/my env/python")["remote"]
        cmd, _ = remote.command(cfg, 2, ["check"])
        self.assertEqual(cmd[:2], ["ssh", "-T"])
        self.assertIn("StrictHostKeyChecking=yes", cmd)
        self.assertIn("BatchMode=yes", cmd)
        self.assertEqual(cmd[-3:-1], ["--", "selected"])
        args = shlex.split(cmd[-1])
        self.assertEqual(args[:5], ["docker", "exec", "-i", "box", "/opt/my env/python"])
        self.assertEqual(args[-6:], [path, "", "--jobs", "2", "--only", "check"])

    def test_powershell_tool_from_skill_uses_one_argument_and_no_shell(self):
        tool = self.base / "adapter with spaces.ps1"
        tool.touch()
        skill = self.base / "SKILL.md"
        skill.write_text('```rsi-remote\n{"tool":"adapter with spaces.ps1"}\n```\n')
        cfg = self.options("--remote-skill", skill)["remote"]
        cmd, env = remote.command(cfg, 1, [])
        self.assertEqual(cmd[:-1], ["pwsh", "-NoProfile", "-NonInteractive", "-File", str(tool)])
        self.assertEqual(env["RSI_REMOTE_SKILL"], str(skill))
        self.assertEqual(env["RSI_REMOTE_HOST"], "")
        with patch("remote_config.shutil.which", return_value=None):
            self.assertEqual(remote_config.check(cfg)["level"], "error")

    def test_ssh_mount_only_exposes_the_verification_channel(self):
        dev = self.base / "agents/developer"
        call = self.base / "controller/logs/turn/call"
        with patch("agents.shutil.which", return_value=sys.executable), \
             patch("agents.os.geteuid", create=True, return_value=1000):
            cmd = agents._mounts(dev, call, None, False, ssh=True)
        self.assertIn(("--bind", str(call / "channel"), "/work/channel"), list(zip(cmd, cmd[1:], cmd[2:])))
        self.assertIn("/verify.py", cmd)
        self.assertNotIn("/npu.py", cmd)
        self.assertNotIn("/work/jobs", cmd)
        self.assertNotIn(str(self.base / ".ssh"), cmd)

    def test_archive_rejects_wrong_scope_traversal_devices_and_links(self):
        for index, name in enumerate(("../out", "round-001/attempt-001/../escape", "/absolute",
                                      "round-001/attempt-001/C:evil", "round-001/attempt-001/aux",
                                      "round-001/attempt-001/link", "round-002/attempt-001/ok.log")):
            stage = self.base / str(index)
            stage.mkdir()
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w") as archive:
                entry = zipfile.ZipInfo(name)
                if name.endswith("/link"):
                    entry.external_attr = 0o120777 << 16
                archive.writestr(entry, b"bad")
            with self.subTest(name=name), self.assertRaises(ValueError):
                remote.unpack(buf, stage, dict(round=1, attempt=1))

    def test_windows_offline_probe_and_ascend_rejection(self):
        with patch("doctor.sys.platform", "win32"), patch("doctor.windows_cli", return_value=sys.executable), \
             patch("doctor._probe", return_value=b"--output-schema --no-subagents --ignore-user-config"), \
             patch("doctor._sandbox") as bwrap, \
             patch("doctor._ascend") as ascend:
            checks = {row["name"]: row["level"] for row in doctor.check()}
            self.assertEqual(checks["windows"], "ok")
            self.assertEqual(checks["codex-exec"], "ok")
            checks = {row["name"]: row["level"] for row in doctor.check(ascend=True)}
            self.assertEqual(checks["windows"], "error")
            bwrap.assert_not_called()
            ascend.assert_not_called()


ADAPTER = """
import io, json, os, shlex, subprocess, sys, zipfile
assert os.environ["RSI_REMOTE_HOST"] == "test-alias"
args = shlex.split(sys.argv[1])
assert args[:5] == ["docker", "exec", "-i", "test-box", "python3"]
data = sys.stdin.buffer.read()
with zipfile.ZipFile(io.BytesIO(data)) as archive:
    names = archive.namelist()
    assert not any(".git/" in n or "memory" in n or "private" in n or "SKILL.md" in n for n in names)
    request = json.loads(archive.read("inbox/request.json"))
    assert set(request) == {"round", "attempt", "requirements", "regression_requirements"}
    assert request["requirements"] == [{"id":"R"}]
    assert 'acceptance/configs/input.txt' in names
os.environ["TEST_WORKER"] = "yes"
sys.exit(subprocess.run([sys.executable, *args[5:]], input=data).returncode)
"""

SCRIPT = """
import os
from pathlib import Path
assert os.environ.get("TEST_WORKER") == "yes"
assert os.environ["RSI_DEVICE"] == "cpu"
assert not Path(".git").exists()
assert Path("value").read_text() == "updated"
assert (Path(__file__).parents[1] / "configs/input.txt").read_text() == "provided"
(Path(os.environ["RSI_OUTPUT"]) / "artifact").write_text("from worker")
print("verified")
"""


def candidate(dev):
    (dev / "workspace/project/value").write_text("updated")
    (dev / "workspace/project/.gitignore").write_text("private.cache\n")
    (dev / "workspace/project/private.cache").write_text("ignored")
    (dev / "acceptance/scripts/check.py").write_text(SCRIPT)
    (dev / "acceptance/configs/input.txt").write_text("provided")
    flow.save(dev / "acceptance/plan.json", dict(version=1, checks=[
        dict(id="unit", script="check.py", assertions=[dict(requirement="R", line="verified")])]))


class Broker(Case):
    def setUp(self):
        super().setUp()
        self.dev = self.base / "agents/developer"
        self.log = self.base / "controller/logs/turn"
        self.log.mkdir(parents=True)
        self.tool = self.base / "custom tool.py"
        self.tool.write_text(ADAPTER)
        self.config = self.options("--remote-tool", self.tool, "--ssh-host", "test-alias",
                                   "--container", "test-box", "--remote-device", "cpu")["remote"]
        self.request = dict(round=1, attempt=1, objective="private", requirements=[dict(id="R", notes="private")],
                            regression_requirements=[])
        for directory in ("workspace/project", "inbox", "acceptance/scripts", "acceptance/configs",
                          "experiments", "channel", "public"):
            (self.dev / directory).mkdir(parents=True)
        flow.save(self.dev / "inbox/request.json", self.request)
        flow.save(self.dev / "public/resources.json", rsi.environment(False, None, self.config))
        flow.git(self.dev / "workspace/project", "init", "-q")
        candidate(self.dev)
        self.output = verification.output_dir(self.dev, self.request)

    def submit(self, *flags, expected=0):
        with remote.serve(self.dev, self.dev / "channel", self.request, self.config, self.log, 30):
            result = subprocess.run([sys.executable, "-I", "-B", verification.__file__, *flags],
                                    cwd=self.dev, capture_output=True, timeout=35)
        self.assertEqual(result.returncode, expected, (result, [p.read_text(errors="replace")
                         for p in self.log.glob("*.log")]))
        return result

    def test_remote_failure_repair_complete_and_tampering(self):
        (self.dev / "workspace/project/value").write_text("broken")
        self.submit(expected=1)
        self.assertIn("AssertionError", (self.output / "unit.log").read_text())
        with self.assertRaisesRegex(ValueError, "remote evidence"):
            remote.require_verified(self.dev, self.request)
        (self.dev / "workspace/project/value").write_text("updated")
        self.submit("--only", "unit")
        with self.assertRaisesRegex(ValueError, "remote evidence"):
            remote.require_verified(self.dev, self.request)
        self.submit("--jobs", "2", "--resume")
        remote.require_verified(self.dev, self.request)
        self.assertEqual((self.output / "artifact").read_text(), "from worker")
        checks = verification.collect(self.dev, self.request, {"R"})
        self.assertEqual(checks[0]["id"], "R")
        self.assertEqual(flow.load(self.output / "results.json")["backend"], "ssh")
        rows = list(metrics.verification_runs(self.dev / "experiments/metrics.jsonl", 0, self.request))
        self.assertEqual([r["status"] for r in rows], ["failed", "passed", "passed"])
        self.assertEqual(rows[-1]["backend"], "ssh")
        self.assertEqual(rows[-1]["checks"]["unit"]["status"], "passed")
        (self.dev / "workspace/project/value").write_text("changed after check")
        with self.assertRaisesRegex(ValueError, "stale"):
            verification.collect(self.dev, self.request, {"R"})
        (self.output / "artifact").write_text("modified")
        with self.assertRaisesRegex(ValueError, "remote evidence"):
            remote.require_verified(self.dev, self.request)

    def test_transport_failure_invalidates_success_and_never_falls_back(self):
        self.submit()
        self.tool.write_text("import sys\nprint('operator-only', file=sys.stderr)\nsys.exit(9)")
        proc = self.submit(expected=2)
        self.assertNotIn(b"operator-only", proc.stderr)
        self.assertTrue(any(b"operator-only" in p.read_bytes() for p in self.log.glob("*.log")))
        with self.assertRaisesRegex(ValueError, "remote evidence"):
            remote.require_verified(self.dev, self.request)
        event = list(metrics.events(self.dev / "experiments/metrics.jsonl"))[-1]
        self.assertEqual(event["status"], "error")
        self.assertEqual(event["checks"], {})

    def test_sensitive_project_file_prevents_transfer(self):
        (self.dev / "workspace/project/.env").write_text("private")
        with patch("remote.transfer") as transfer:
            self.submit(expected=2)
            transfer.assert_not_called()
        self.assertFalse(self.output.exists())

    def test_local_only_cannot_satisfy_ssh_run(self):
        (self.dev / "acceptance/scripts/check.py").write_text("print('verified')")
        self.submit("--local")
        verification.collect(self.dev, self.request, {"R"})
        with self.assertRaisesRegex(ValueError, "remote evidence"):
            remote.require_verified(self.dev, self.request)


NATIVE_CLI = r"""
import json, subprocess, sys, uuid
from pathlib import Path
args = sys.argv[1:]
prompt = sys.stdin.buffer.read().decode()
request = json.loads(Path("inbox/request.json").read_text(encoding="utf-8"))
role = Path.cwd().name
assert "test-alias" not in prompt and "test-box" not in prompt
assert Path("public/baseline/value").read_text() == "initial"
assert Path(args[args.index("--output-schema")+1]).is_file()
assert "--ignore-user-config" in args
session = args[args.index("resume")+1] if "resume" in args else str(uuid.uuid4())
print(json.dumps(dict(type="thread.started", thread_id=session)))
if role == "developer":
    assert "SSH" in prompt and "python verify.py" in prompt
    assert args[args.index("--sandbox")+1] == "workspace-write"
    Path("workspace/project/value").write_text("updated")
    Path("acceptance/configs/input.txt").write_text("provided")
    Path("acceptance/scripts/check.py").write_text(SCRIPT)
    plan = dict(version=1, checks=[dict(id="unit", script="check.py",
                                      assertions=[dict(requirement="R", line="verified")])])
    Path("acceptance/plan.json").write_text(json.dumps(plan))
    subprocess.run([sys.executable, "-I", "-B", "verify.py"], check=True, stdout=sys.stderr)
    answer = dict(status="passed", report=None)
elif role == "reviewer":
    assert args[args.index("--sandbox")+1] == "read-only"
    assert not Path("public/resources.json").exists()
    assert not Path("inbox/delivery/evidence").exists()
    assert Path("inbox/delivery/acceptance/scripts/check.py").is_file()
    answer = dict(report="reviewed", findings=[], rechecks=[], scope_changed=False)
elif "review_path" not in request:
    assert "SSH" in prompt
    answer = dict(requirements=[dict(id="R",description="Update",acceptance_criteria=["test"],sources=[])],
                  constraints=[])
else:
    assert json.loads(Path(request["results_path"]).read_text())["backend"] == "ssh"
    answer = dict(action="complete", summary="passed", decisions=[], resolutions=[],
                  acceptance_review=dict(objective_covered=True, summary="checked",
                                         checks=[dict(id="R", passed=True, evidence="unit.log")]))
Path(args[args.index("-o")+1]).write_text(json.dumps(answer))
"""


class EndToEnd(Case):
    def test_interactive_skill_to_private_broker_to_final_export(self):
        repo, runs = self.base / "repo", self.base / "runs"
        repo.mkdir()
        flow.git(repo, "init", "-q")
        (repo / "value").write_text("initial")
        flow.git(repo, "add", "value")
        flow.git(repo, "-c", "user.name=test", "-c", "user.email=test@example.org", "commit", "-qm", "base")
        task = self.base / "task.json"
        flow.save(task, dict(requirement="Update value"))
        skill = self.base / "codex/skills/custom-directory"
        skill.mkdir(parents=True)
        (skill / "adapter.py").write_text(ADAPTER)
        (skill / "SKILL.md").write_text("---\nname: remote\n---\n~~~rsi-remote\n"
                                       '{"host":"test-alias","container":"test-box","device":"cpu","tool":"adapter.py"}'
                                       "\n~~~\n")
        popen = subprocess.Popen
        calls = []

        def fake_cli(cmd, *args, **kwargs):
            if cmd[0] == "test-codex":
                calls.append(kwargs["cwd"].name)
                cmd = [sys.executable, "-I", "-B", "-c", "SCRIPT=" + repr(SCRIPT) + "\n" + NATIVE_CLI, *cmd[1:]]
            return popen(cmd, *args, **kwargs)

        with patch("doctor.check", return_value=[]), patch("doctor.windows_cli", return_value="test-codex"), \
             patch("rsi.Codex", side_effect=lambda *a, **kw: agents.Codex(*a, **dict(kw, windows=True))), \
             patch("subprocess.Popen", side_effect=fake_cli), patch("remote_config.interactive", return_value=True), \
             patch("builtins.input", side_effect=["1"]), redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            self.assertEqual(rsi.execute(self.args(task, "--repo", repo, "--runs", runs, "--timeout", 30)), 0)
        self.assertEqual(calls, ["leader", "developer", "reviewer", "leader"])
        out, = runs.glob("rsi-*")
        self.assertEqual((out / "final/project/value").read_text(), "updated")
        self.assertEqual((repo / "value").read_text(), "initial")
        self.assertEqual((out / "final/evidence/attempt-001/artifact").read_text(), "from worker")
        self.assertIn("SSH", (out / "final/evidence/self-test.md").read_text(encoding="utf-8"))
        development, = [e for e in metrics.events(out / "controller/metrics.jsonl") if e["stage"] == "develop"]
        self.assertEqual(development["verification"][0]["backend"], "ssh")
        self.assertIn("SSH 验收 #1", metrics.render(metrics.timing(out / "controller/metrics.jsonl")))
        for path in (out / "final").rglob("*"):
            if path.is_file():
                self.assertNotIn(b"test-alias", path.read_bytes())
                self.assertNotIn(b"test-box", path.read_bytes())
