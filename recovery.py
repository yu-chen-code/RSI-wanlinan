"""Resume older runs and retry transient Codex transport failures."""
import json
import os
from pathlib import Path
import re
import sys
import time

from flow import check_directory, load, save


def migrate_leader(out: Path):
    """Rename private role state under the run lock. Re-entry after each move is safe."""
    private = out / "controller"
    old = out / "agents/intake"
    current = out / "agents/leader"
    home = private / "homes/intake"
    sessions = private / "sessions.json"
    ids = load(sessions) if sessions.exists() else {}
    if "intake" in ids and "leader" in ids:
        raise ValueError("Conflicting intake and leader sessions")

    # Move the workspace last so the cached skill is never exposed under two names.
    moves = []
    for src, dst in ((home, home.with_name("leader")), (old, current)):
        if os.path.lexists(src):
            check_directory(src.parent)
            check_directory(src)
            if os.path.lexists(dst):
                raise ValueError(f"Conflicting role directories: {src} and {dst}")
            moves.append((src, dst))
    if os.path.lexists(old):
        skills = old / ".agents/skills"
        cached = skills / "rsi-intake"
        if os.path.lexists(cached):
            for path in (skills.parent, skills, cached):
                check_directory(path)
            if os.path.lexists(skills / "rsi-leader"):
                raise ValueError("Conflicting cached leader skills")
            moves.insert(0, (cached, skills / "rsi-leader"))
    for src, dst in moves:
        src.rename(dst)
    if "intake" in ids:
        ids["leader"] = ids.pop("intake")
        save(sessions, ids)


class RoleFailure(RuntimeError):
    """Only retain a category and safe reset hint outside the private CLI log."""

    def __init__(self, message, kind="transport", retry_hint=None):
        super().__init__(message)
        self.kind, self.retry_hint = kind, retry_hint


class TransportError(RoleFailure):
    """Transient failure before the role performed any observable work."""


def _tail(path):
    with path.open("rb") as stream:
        stream.seek(max(0, stream.seek(0, 2) - 16384))
        return stream.read().decode(errors="replace").strip().splitlines()


def cli_failure(log: Path):
    """Classify terminal CLI events even after tool calls. Ignore tool output and earlier reconnects."""
    lines = _tail(log / "events.jsonl")
    if lines:
        try:
            event = json.loads(lines[-1])
        except ValueError:
            return "protocol", None
        if not isinstance(event, dict) or event.get("type") not in ("error", "turn.failed"):
            return "cli", None
        error = event.get("error", event)
        if isinstance(error, dict):
            message = " ".join(str(error.get(k, "")) for k in ("code", "type", "message"))
        else:
            message = str(error)
    else:
        lines = _tail(log / "stderr.log")
        message = lines[-1] if lines else ""
    match = re.search(r"try again (?:at ([A-Za-z]{3,9} \d{1,2}(?:st|nd|rd|th)?,? \d{4},? "
                      r"\d{1,2}:\d{2}(?: [AP]M)?)|in (\d+ (?:seconds?|minutes?|hours?|days?)))", message, re.I)
    hint = (match[1] or match[2]) if match else None
    for kind, pattern in (
        ("io", r"disk quota exceeded|no space left on device"),
        ("quota_exhausted", r"usage[_ ]limit|quota|billing|out of credits|insufficient credits|credit balance"),
        ("context_limit", r"context[_ ](?:length|window)|too many input tokens|prompt is too long"),
        ("auth", r"auth|permission|access denied|\b(401|403)\b"),
        ("configuration", r"unsupported|invalid|not supported|not found|\b(400|404)\b"),
        ("rate_limit", r"rate[_ ]limit|too many requests|(?:status(?: code)?|http(?:/\d(?:\.\d)?)?)[: =]+429\b"),
        ("transport", r"(?:status(?: code)?|http(?:/\d(?:\.\d)?)?)[: =]+(?:500|502|503|504)\b|"
                      r"connection (?:reset|refused|timed out)|temporary failure in name resolution|"
                      r"stream disconnected before completion|service temporarily unavailable"),
    ):
        if re.search(pattern, message, re.I):
            return kind, hint
    return "cli", None


def transient(log: Path, kind=None):
    """Retry only a temporary failure before tools, an answer or a job."""
    if (kind or cli_failure(log)[0]) not in ("transport", "rate_limit"):
        return False
    call = log / "call"
    answer = call / "answer.json"
    if answer.is_symlink() or answer.exists() or any((call / "channel").iterdir()):
        return False
    with (log / "events.jsonl").open(encoding="utf-8", errors="replace") as stream:
        for line in stream:
            try:
                event = json.loads(line)
            except ValueError:
                return False
            if not isinstance(event, dict) or event.get("type") not in {
                    "thread.started", "turn.started", "error", "turn.failed"}:
                return False
    return True


def failure_details(exc, record):
    kind = "controller"
    if isinstance(exc, RoleFailure):
        kind = exc.kind
    elif isinstance(exc, KeyboardInterrupt):
        kind = "interrupted"
    elif isinstance(exc, TimeoutError):
        kind = "timeout"
    elif isinstance(exc, OSError):
        kind = "io"
    elif isinstance(exc, (ValueError, KeyError)):
        kind = "validation"
    failure = dict(kind=kind, role=record["role"], stage=record["stage"],
                   round=record["round"], attempt=record["attempt"])
    if record.get("logs"):
        failure["log"] = record["logs"][-1]
    if getattr(exc, "retry_hint", None):
        failure["retry_hint"] = exc.retry_hint
    return failure


def recovery_hint(failure):
    kind = failure["kind"]
    if kind == "quota_exhausted":
        hint = f"（服务提示 {failure['retry_hint']}）" if failure.get("retry_hint") else ""
        return f"额度恢复后{hint}执行 --resume RUN，继续当前 {failure['stage']} 阶段。"
    if kind == "context_limit":
        return "执行 --resume RUN，用新会话继续当前角色的工作，保留工作区。"
    return "检查当前阶段的失败记录，处理原因后执行 --resume RUN。"


def checkpoint_failure(out, state):
    """Explain older CLI exits for --status without editing the checkpoint."""
    if state.get("failure") or state.get("status") != "error":
        return state.get("failure")
    # Never follow a path embedded in a CLI message. Require the local log name
    # to match the failed stage, round and attempt.
    name = re.split(r"[/\\]", str(state.get("error", "")))[-1]
    expected = f"{state['round']:03d}-{state['stage']}-"
    if not name.startswith(expected) or not re.fullmatch(r"\d+-[a-z_]+-[a-f0-9]{10}", name):
        return None
    log = out / "controller/logs" / name
    try:
        request = json.loads((log / "request.json").read_text(encoding="utf-8"))
        if not isinstance(request, dict) or (request.get("round"), request.get("attempt", 1)) != (
                state["round"], state.get("attempt", 1)):
            return None
        kind, hint = cli_failure(log)
    except (OSError, ValueError):
        return None
    result = dict(kind=kind, log=name, stage=state["stage"], round=state["round"], attempt=state.get("attempt", 1))
    if hint:
        result["retry_hint"] = hint
    return result


def invoke(run, *, stage, private, retries, delay):
    for attempt in range(retries + 1):
        try:
            return run()
        except TransportError as exc:
            if attempt == retries:
                raise
            seconds = min(300, delay * 2 ** attempt)
            entry = dict(time=int(time.time()), stage=stage, retry=attempt + 1,
                         limit=retries, wait_seconds=seconds, reason=exc.kind)
            with (private / "retries.jsonl").open("a", encoding="utf-8") as f:
                print(json.dumps(entry), file=f)
            print(f"RSI: transient Codex failure in {stage}, retry {attempt + 1}/{retries}"
                  f" in {seconds}s", file=sys.stderr, flush=True)
            time.sleep(seconds)
