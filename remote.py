"""Developer verification broker. Only the controller can select a transport or target."""
from contextlib import contextmanager
import hashlib
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
from uuid import uuid4
import zipfile

import flow
import metrics
import remote_config
import verification as verify


HERE = Path(__file__).resolve().parent
MAX_EVIDENCE = 512 * 1024 * 1024


def command(config, jobs, only):
    """The adapter receives one POSIX command, binary stdin/stdout and inherited local SSH auth."""
    remote_config.validate(config)
    worker = (HERE / "remote_worker.py").read_text(encoding="utf-8")
    args = [config["python"], "-I", "-B", "-c", worker, config.get("workdir", ""),
            config.get("device", ""), "--jobs", str(jobs)]
    if only:
        args += ["--only", *only]
    if "container" in config:
        args = ["docker", "exec", "-i", config["container"], *args]
    env = os.environ.copy()
    if "tool" in config:
        tool = config["tool"]
        if tool.lower().endswith(".py"):
            local = [sys.executable, "-I", tool]
        elif tool.lower().endswith(".ps1"):
            local = ["pwsh", "-NoProfile", "-NonInteractive", "-File", tool]
        else:
            local = [tool]
        for name in ("host", "skill"):
            env["RSI_REMOTE_" + name.upper()] = config.get(name, "")
    else:
        local = ["ssh", "-T", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes", "-o", "ForwardAgent=no",
                 "-o", "ConnectTimeout=15", "--", config["host"]]
    return [*local, shlex.join(args)], env


def prepare(dev, stage, request, only):
    flow.check_directory(dev / "workspace")
    project = dev / "workspace/project"
    flow.check_tree(project, project=True)
    flow.check_tree(dev / "acceptance")
    active = {row["id"] for row in request["requirements"]} | set(request["regression_requirements"])
    checks = verify.validate_plan(dev, active)
    verify.require(set(only) <= checks.keys(), "Unknown check")
    target = stage / "workspace/project"
    target.mkdir(parents=True)
    # Match the pending Git delivery, excluding ignored caches and local configuration.
    files = flow.git(project, "ls-files", "-z", "--cached", "--others", "--exclude-standard")
    for name in files.split(b"\0"):
        if not name:
            continue
        path = Path(os.fsdecode(name))
        if (path.is_absolute() or ".." in path.parts or ".git" in path.parts
                or {".ssh", ".aws", ".gnupg"}.intersection(path.parts)
                or path.name in (".env", ".netrc", "id_rsa", "id_ed25519")):
            raise ValueError("Unexpected or sensitive project path in SSH snapshot")
        if (project / path).is_file():
            (target / path).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(project / path, target / path)
    flow.copy_acceptance(dev / "acceptance", stage / "acceptance")
    (stage / "inbox").mkdir()
    minimal = dict(round=request["round"], attempt=request["attempt"],
                   requirements=[dict(id=i) for i in sorted(active)], regression_requirements=[])
    flow.save(stage / "inbox/request.json", minimal)
    shutil.copyfile(HERE / "verification.py", stage / "verification.py")
    return active


def unpack(stream, stage, request):
    """Never merge remote paths into a role directory or extract arbitrary ZIP entries."""
    output = stage / "experiments"
    output.mkdir()
    prefix = verify.output_dir(stage, request).relative_to(output)
    with zipfile.ZipFile(stream) as archive:
        entries = archive.infolist()
        verify.require(len(entries) <= 10000 and sum(i.file_size for i in entries) <= MAX_EVIDENCE,
                       "Remote evidence exceeds limit")
        for item in entries:
            name = item.filename
            path = PurePosixPath(name)
            mode = stat.S_IFMT(item.external_attr >> 16)
            if (name != path.as_posix() or path.is_absolute() or ".." in path.parts
                    or any(c in name for c in "\\:\0") or mode not in (0, stat.S_IFREG)
                    or any(PureWindowsPath(p).is_reserved() or p.endswith((" ", ".")) for p in path.parts)
                    or not (name == "metrics.jsonl" or path.is_relative_to(prefix.as_posix()))):
                raise ValueError("Unexpected remote evidence entry")
            target = output / path
            target.parent.mkdir(parents=True, exist_ok=True)
            with archive.open(item) as src, target.open("xb") as dst:
                shutil.copyfileobj(src, dst)


def transfer(config, jobs, only, stage, request, log, stop, deadline):
    cmd, env = command(config, jobs, only)
    with tempfile.TemporaryFile() as src, tempfile.TemporaryFile() as dest, log.open("wb") as stderr:
        with zipfile.ZipFile(src, "w", zipfile.ZIP_DEFLATED) as archive:
            for path in stage.rglob("*"):
                archive.write(path, path.relative_to(stage).as_posix())
        src.seek(0)
        if stop.is_set() or time.monotonic() >= deadline:
            raise TimeoutError("Developer session closed before SSH submission")
        with subprocess.Popen(cmd, env=env, stdin=src, stdout=dest, stderr=stderr, cwd=log.parent) as process:
            while process.poll() is None:
                if stop.is_set() or time.monotonic() >= deadline or os.fstat(dest.fileno()).st_size > MAX_EVIDENCE:
                    process.kill()
                    raise TimeoutError("Remote job interrupted or output limit exceeded")
                time.sleep(0.1)
            if process.returncode:
                raise RuntimeError(f"SSH or remote worker failed (exit {process.returncode})")
        verify.require(os.fstat(dest.fileno()).st_size <= MAX_EVIDENCE, "Remote evidence exceeds limit")
        unpack(dest, stage, request)


def evidence_hash(folder):
    h = hashlib.sha256()
    for path in sorted(folder.rglob("*")):
        if path.is_file():
            h.update(path.relative_to(folder).as_posix().encode() + b"\0" + verify.digest(path).encode())
    return h.hexdigest()


def require_verified(dev, request):
    stamp = dev.parents[1] / "controller/remote.sha256"
    attempt = verify.output_dir(dev, request)
    flow.check_tree(attempt)
    verify.require(stamp.is_file() and stamp.read_text(encoding="ascii") == evidence_hash(attempt),
                   "SSH backend requires current full remote evidence")


def execute(dev, request, config, options, destination, log, stop, deadline):
    jobs, only = options["jobs"], options["only"]
    verify.require(type(jobs) is int and 1 <= jobs <= 16 and type(only) is list
                   and all(type(x) is str for x in only), "Invalid verification request")
    private = dev.parents[1] / "controller"
    stamp = private / "remote.sha256"
    stamp.unlink(missing_ok=True)
    flow.check_directory(dev / "inbox")
    verify.require(flow.load(dev / "inbox/request.json") == request, "Developer handoff changed")
    revision = verify.fingerprint(dev)
    with tempfile.TemporaryDirectory(dir=private) as tmp:
        stage = Path(tmp)
        active = prepare(dev, stage, request, only)
        staged = verify.fingerprint(stage)
        transfer(config, jobs, only, stage, request, log, stop, deadline)
        output = verify.output_dir(stage, request)
        results = flow.load(output / "results.json")
        verify.require(results["revision"] == staged and verify.fingerprint(dev) == revision,
                       "Remote evidence or local input changed")
        passed = all(row.get("passed") is True for row in results["checks"].values())
        if passed and not only:
            verify.collect(stage, request, active)
        # Remote input contains only IDs. Bind the returned evidence to the complete local handoff too.
        results.update(backend="ssh", remote_revision=staged, revision=revision)
        if "device" in config:
            results["requested_device"] = config["device"]
        flow.save(output / "results.json", results)
        timing, = metrics.verification_runs(stage / "experiments/metrics.jsonl", 0, request)
        verify.require(timing["checks"].keys() == results["checks"].keys(), "Missing remote verification timing")
        shutil.copytree(output, destination)
        if passed and not only:
            stamp.write_text(evidence_hash(output), encoding="ascii")
        return dict(ok=passed, timing={"checks": timing["checks"]})


@contextmanager
def serve(dev, channel, request, config, log, timeout):
    """One channel per live Developer call. No shell command, host or path comes from the role."""
    stop = threading.Event()
    deadline = time.monotonic() + timeout
    token = uuid4().hex
    flow.check_directory(channel)
    flow.save(channel / "active.json", dict(token=token, timeout=timeout))

    def poll():
        while not stop.wait(0.1):
            for path in channel.glob(token + "-*.request"):
                if not re.fullmatch(token + r"-[0-9a-f]{32}\.request", path.name):
                    continue
                if stop.is_set():
                    return
                started, wall = time.monotonic(), time.time()
                details = log / ("ssh-" + path.stem[-32:] + ".log")
                try:
                    flow.check_directory(channel)
                    verify.require(path.is_file() and not path.is_symlink() and path.stat().st_size <= 65536,
                                   "Invalid verification request file")
                    options = flow.load(path)
                    path.unlink()
                    result = execute(dev, request, config, options, path.with_suffix(".out"),
                                     details, stop, deadline)
                except Exception as exc:
                    # Raw SSH errors may contain hostnames or identity paths. Keep them controller-only.
                    with details.open("a", encoding="utf-8") as stream:
                        print(type(exc).__name__, str(exc), file=stream)
                    path.unlink(missing_ok=True)
                    result = dict(ok=False, error=f"Remote verification failed ({type(exc).__name__}). "
                                  f"Ask the operator to check {log.name}/{details.name}", timing={"checks": {}})
                result["timing"].update(backend="ssh", round=request["round"], attempt=request["attempt"],
                                        started_at=wall, seconds=round(time.monotonic() - started, 6),
                                        status="error" if "error" in result else "passed" if result["ok"] else "failed")
                flow.save(path.with_suffix(".reply"), result)

    thread = threading.Thread(target=poll, name="rsi-ssh")
    thread.start()
    try:
        yield
    finally:
        stop.set()
        thread.join()
        (channel / "active.json").unlink(missing_ok=True)
