"""Small, content-free timing records. Never log prompts or command output here."""
import json
from pathlib import Path
import time


def usage(path):
    with path.open(encoding="utf-8", errors="replace") as stream:
        return parse(stream)


def parse(stream):
    counts = dict(commands=0, edits=0, tools=0)
    tokens = {}
    for line in stream:
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        if event.get("type") == "item.completed":
            field = {"command_execution": "commands", "file_change": "edits",
                     "tool_call": "tools"}.get(event.get("item", {}).get("type"))
            if field:
                counts[field] += 1
        if event.get("type") == "turn.completed":
            tokens = {k: v for k, v in (event.get("usage") or {}).items()
                      if k.endswith("_tokens") and type(v) is int}
    return dict(counts, session_cumulative_tokens=tokens)


def log(folder, event):
    with (Path(folder) / "metrics.jsonl").open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(event, ensure_ascii=False) + "\n")


def summary(path):
    """Summarize call durations without summing cumulative session token counters."""
    roles = {}
    if path.is_file():
        with path.open(encoding="utf-8") as stream:
            for line in stream:
                try:
                    event = json.loads(line)
                except ValueError:  # A status read may overlap an append.
                    continue
                row = roles.setdefault(event["role"], dict(calls=0, seconds=0, commands=0, edits=0, tools=0))
                row["calls"] += 1
                for key in ("seconds", "commands", "edits", "tools"):
                    row[key] += event.get(key, 0)
                if event.get("session_cumulative_tokens"):
                    row["latest_session_tokens"] = event["session_cumulative_tokens"]
    return roles


def invoke(ask, stage, root, request, schema, state, ticket):
    if "policy" not in state:
        return ask(stage, root, request, schema)
    started = time.monotonic()
    success = False
    try:
        answer = ask(stage, root, request, schema)
        success = True
        return answer
    finally:
        elapsed = round(time.monotonic() - started, 6)
        state["spent"] += elapsed
        if state["dispatch"] == "repair":
            state["attempt_seconds"] = state.get("attempt_seconds", 0) + elapsed
        record = dict(stage=stage, role=root.name, round=state["round"], attempt=state["attempt"],
                      ticket=ticket, seconds=elapsed, returned=success)
        if getattr(ask, "last_usage", None):
            record.update(ask.last_usage)
        log(root.parents[1] / "controller", record)
