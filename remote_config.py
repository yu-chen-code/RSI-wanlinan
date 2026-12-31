"""Operator-owned execution settings. Never auto-load a target repository's skill."""
import json
import os
from pathlib import Path
import re
import shutil
import sys

from settings import _unique


FIELDS = ("host", "container", "python", "workdir", "tool", "device")
NAME = r"[A-Za-z0-9][A-Za-z0-9_.-]*"


def arguments(parser):
    group = parser.add_argument_group("remote acceptance (local controller, remote Python)")
    group.add_argument("--remote-skill", help="installed skill name or path to a trusted SKILL.md")
    group.add_argument("--remote-tool", help="local SSH adapter executable, .py or .ps1 file")
    group.add_argument("--ssh-host", dest="remote_host", help="alias from your local SSH config")
    group.add_argument("--container", dest="remote_container", help="existing Docker container, if needed")
    group.add_argument("--remote-python", help="remote Python executable (default: python3)")
    group.add_argument("--remote-workdir", help="existing absolute parent of temporary remote jobs")
    group.add_argument("--remote-device", help="required hardware, e.g. npu, cuda or cpu")


def skills(name="remote"):
    """Match the declared name too, e.g. a skill installed under a different directory."""
    home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    found = []
    for directory in (home / "skills", Path.home() / ".agents/skills"):
        for path in sorted(directory.glob("*/SKILL.md")):
            try:
                with path.open(encoding="utf-8-sig") as stream:
                    meta = stream.read(4096).split("---", 2)
                match = len(meta) == 3 and not meta[0].strip() and re.search(
                    r"""(?m)^name:\s*['"]?([a-zA-Z0-9_.-]+)['"]?\s*$""", meta[1])
                if (match and match[1] == name) or (not match and path.parent.name == name):
                    found.append(path.resolve(strict=True))
            except (OSError, UnicodeError):
                continue
    return list(dict.fromkeys(found))


def read_skill(value):
    if re.fullmatch(NAME, value):
        matches = skills(value)
        if len(matches) != 1:
            raise ValueError("Skill missing or ambiguous. Specify --remote-skill PATH/TO/SKILL.md")
        path = matches[0]
    else:
        path = Path(value).expanduser()
        if path.is_dir():
            path /= "SKILL.md"
        path = path.resolve(strict=True)
    if path.name != "SKILL.md" or not path.is_file():
        raise ValueError("--remote-skill must point to a trusted SKILL.md")
    text = path.read_text(encoding="utf-8-sig")
    # Markdown is guidance, never shell code. Only a deliberately marked block sets defaults.
    blocks = re.findall(r"(?ms)^(```|~~~)rsi-remote[ \t]*\n(.*?)^\1[ \t]*$", text)
    if len(blocks) > 1 or not text.strip():
        raise ValueError("Expected one non-empty skill with at most one rsi-remote block")
    values = json.loads(blocks[0][1], object_pairs_hook=_unique) if blocks else {}
    if not isinstance(values, dict) or values.keys() - set(FIELDS):
        raise ValueError("Invalid rsi-remote fields")
    if isinstance(values.get("tool"), str):
        values["tool"] = str(path.parent / Path(values["tool"]).expanduser())
    return path, text, values


def interactive():
    if not sys.stdin or not sys.stdin.isatty():
        return False
    if os.name != "nt":
        return True
    # Windows reports NUL (including subprocess.DEVNULL) as a tty as well.
    import ctypes
    import msvcrt
    mode = ctypes.c_uint()
    handle = ctypes.c_void_p(msvcrt.get_osfhandle(sys.stdin.fileno()))
    return bool(ctypes.windll.kernel32.GetConsoleMode(handle, ctypes.byref(mode)))


def ask(message):
    if not interactive():
        raise ValueError("Non-interactive launch requires --backend local, --backend ascend, "
                         "or --backend ssh with --ssh-host/--remote-tool or a configured --remote-skill")
    print(message, end=" ", flush=True, file=sys.stderr)
    try:
        return input().strip()
    except EOFError:
        raise ValueError("Execution target not selected. Specify --backend or a remote target") from None


def choose():
    choices = skills() if interactive() else []
    for i, path in enumerate(choices, 1):
        print(f"  {i}. {path}", file=sys.stderr)
    mode = ask("在哪执行验收？local 本地 / ssh 远端 / ascend 本机八卡 / skill 自选技能 / tool 自有工具"
               + (" / 输入上方技能编号" if choices else "") + "：")
    if mode.isdecimal() and 1 <= int(mode) <= len(choices):
        return "ssh", str(choices[int(mode) - 1]), None
    if mode == "skill":
        return "ssh", ask("可信 remote 技能名称或 SKILL.md 路径："), None
    if mode == "tool":
        return "ssh", None, ask("本地远程工具路径：")
    if mode not in ("local", "ssh", "ascend"):
        raise ValueError("Select local, ssh, ascend or a remote skill/tool")
    return mode, None, None


def validate(values):
    if not isinstance(values, dict) or values.keys() - {*FIELDS, "skill"} or "python" not in values:
        raise ValueError("Invalid remote configuration")
    if not all(isinstance(v, str) and v.strip() and not re.search(r"[\x00-\x1f]", v)
               for v in values.values()):
        raise ValueError("Remote settings must be non-empty single-line strings")
    for key in ("host", "container", "device"):
        if key in values and not re.fullmatch(NAME, values[key]):
            raise ValueError(f"Invalid remote {key}. Use a plain name or SSH alias")
    if "host" not in values and "tool" not in values:
        raise ValueError("SSH needs --ssh-host or --remote-tool")
    if "workdir" in values and not values["workdir"].startswith("/"):
        raise ValueError("--remote-workdir must be absolute on the remote system")
    if values.get("python", "").startswith("-"):
        raise ValueError("--remote-python must be a single executable")


def resolve(args, previous):
    explicit = {k: getattr(args, "remote_" + k) for k in FIELDS if getattr(args, "remote_" + k) is not None}
    skill = args.remote_skill
    backend = args.backend
    if args.resume:
        if explicit or skill is not None:
            raise ValueError("Remote options are fixed on resume. Omit all remote flags")
        if backend and previous and backend != previous["backend"]:
            raise ValueError("Cannot change the backend on resume")
        return previous.get("backend", backend or "local"), previous.get("remote")
    if explicit or skill is not None:
        if backend and backend != "ssh":
            raise ValueError("Remote options require --backend ssh")
        backend = "ssh"
    if not backend and args.task:
        backend, skill, tool = choose()
        if tool is not None:
            explicit["tool"] = tool
    if backend != "ssh":
        return backend or "local", None
    values = {}
    if skill is not None:
        path, text, values = read_skill(skill)
        values["skill"] = str(path)
    values.update(explicit)
    if "host" not in values and "tool" not in values and not args.doctor:
        if skill is not None and interactive():
            aliases = sorted(set(re.findall(r"(?<![\w-])ssh[ \t]+(" + NAME + r")\b", text)))
            print(f"请按 {path} 的分配、容器和调度规则选择目标。技能中的 SSH 别名："
                  + (", ".join(aliases) or "未列出"), file=sys.stderr)
        target = ask("本地 SSH 别名（必须排队或有自定义登录流程时输入 /tool）：")
        if target == "/tool":
            values["tool"] = ask("本地远程工具路径：")
        else:
            values["host"] = target
        for key, label in (("container", "已有 Docker 容器（留空直连）"), ("python", "远端 Python（默认 python3）"),
                           ("workdir", "远端工作父目录（默认系统临时目录）"), ("device", "验收设备（如 npu，可留空）")):
            if key not in values and (value := ask(label + "：")):
                values[key] = value
    values.setdefault("python", "python3")
    validate(values)
    if "tool" in values:
        tool = Path(values["tool"]).expanduser().resolve(strict=True)
        script = tool.suffix.lower() in (".py", ".ps1")
        binary = tool.suffix.lower() == ".exe" if os.name == "nt" else os.access(tool, os.X_OK)
        if not tool.is_file() or not (script or binary):
            raise ValueError("Expected an executable, .py or .ps1 remote adapter")
        values["tool"] = str(tool)
    return backend, values


def check(values):
    validate(values)
    if "tool" in values:
        ok = Path(values["tool"]).is_file()
        if values["tool"].lower().endswith(".ps1"):
            ok = ok and bool(shutil.which("pwsh"))
    else:
        ok = bool(shutil.which("ssh"))
    return dict(name="ssh", level="ok" if ok else "error",
                message="本地传输程序可用。未连接远端或检查设备。" if ok else
                "请检查 OpenSSH 或 --remote-tool 路径，.ps1 工具需要 pwsh。")
