"""Offline prerequisites. Never start a role, reserve devices or create a run."""
import ctypes
import math
import os
from pathlib import Path
import shutil
import subprocess
import sys


SKILLS = Path(__file__).resolve().parent / ".agents/skills"
REVIEW = "rsi-reviewer/independent-code-review"
SKILL_FILES = (
    "rsi-leader/SKILL.md", "rsi-leader/performance-planning/SKILL.md",
    "rsi-leader/graph-opportunities/SKILL.md", "rsi-developer/SKILL.md",
    "rsi-developer/training-optimization/SKILL.md", "rsi-developer/ascend-profiling/SKILL.md",
    "rsi-developer/memory-optimization/SKILL.md", "rsi-reviewer/SKILL.md", f"{REVIEW}/SKILL.md",
    f"{REVIEW}/agents/openai.yaml", f"{REVIEW}/scripts/collect-review-context.py",
    *(f"{REVIEW}/references/{name}.md" for name in (
        "risk-analysis", "counterexample-design", "review-standards", "severity-classification")),
    *(f"{REVIEW}/references/domains/{name}.md" for name in (
        "api-compatibility", "compiler", "concurrency", "data-persistence", "distributed-systems",
        "distributed-training", "memory-management", "numerical-computing")),
)


def _skills(add):
    for name in SKILL_FILES:
        path = SKILLS / name
        try:
            valid = (path.resolve(strict=True) == path and path.is_file()
                     and path.read_text(encoding="utf-8").strip())
        except (OSError, UnicodeError, RuntimeError):
            valid = False
        if not valid:
            add("skills", False, "", f"缺少有效的 .agents/skills/{name}，请保留隐藏目录并重新安装。")
            return
    add("skills", True, "三角色技能、性能专项和独立检视资料可读。", "")


def _probe(*argv, env=None, timeout=10, cwd=None):
    """Commands can print credentials, proxy URLs or local configuration. Never echo them."""
    try:
        result = subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, timeout=timeout, env=env, cwd=cwd, check=True)
    except (OSError, subprocess.SubprocessError):
        return None
    return result.stdout


def _repository(add, repo):
    # Inspect the commit the controller will clone, not staged or untracked files.
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_TERMINAL_PROMPT="0")
    tree = _probe("git", "-C", str(repo), "ls-tree", "--full-tree", "-rz", "HEAD", env=env)
    if tree is None or not ((repo / ".git").exists() or (repo / "HEAD").is_file()):
        add("repo", False, "", "请指定有可读 HEAD 提交的本地 Git 仓库根目录。")
    else:
        regular = all(row[:6] in (b"100644", b"100755") for row in tree.split(b"\0") if row)
        add("repo", regular, "HEAD 只含普通文件。", "HEAD 含符号链接或子模块，请改用普通文件。")


def _paths(add, ascend, assets, runs, minimum):
    if assets is not None:
        add("assets", assets.is_dir() and os.access(assets, os.R_OK | os.X_OK),
            "输入目录可访问。", "请用 --assets 指定可读取的输入目录。")
    elif ascend:
        add("assets", False, "", "Ascend 模式需要 --assets 输入目录。")
    if ascend:
        paths = [p for p in (assets, runs) if p is not None]
        add("mount-paths", all(not p.is_relative_to("/tmp") for p in paths),
            "挂载路径可用。", "Ascend 的资产与运行目录须位于 /tmp 之外。")
    if runs is None:
        return
    if assets is not None:
        add("separation", not (assets.is_relative_to(runs) or runs.is_relative_to(assets)),
            "资产目录与运行目录分离。", "--assets 与 --runs 不能相同或互相包含。")
    # Find the filesystem of a future directory without creating it.
    parent = runs
    while not parent.exists() and parent != parent.parent:
        parent = parent.parent
    writable = parent.is_dir() and os.access(parent, os.W_OK | os.X_OK)
    add("runs", writable, "运行目录或最近的父目录可写。", "请为 --runs 选择可写的目录。")
    if writable:
        free = shutil.disk_usage(parent).free / (1 << 30)
        add("disk", free > 0 and math.isfinite(minimum) and 0 <= minimum <= free, f"可用 {free:.2f} GiB。",
            f"可用 {free:.2f} GiB，请检查空间或最低可用空间设置（{minimum:g} GiB）。")


def _sandbox(add, cli):
    from agents import system_paths

    # Mirror the role's executable layout without mounting its home, auth or project.
    resources = cli.parent.parent / "codex-resources" if cli else None
    bwrap = shutil.which("bwrap") or (resources and str(resources / "bwrap"))
    if not bwrap or not os.access(bwrap, os.X_OK):
        add("bwrap", False, "", "请安装可执行的 bubblewrap（bwrap）或完整的 Codex CLI 资源包。")
        return
    args = [bwrap, "--die-with-parent", "--new-session", "--unshare-pid", "--unshare-ipc",
            "--cap-drop", "ALL", "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp", "--chdir", "/tmp"]
    if os.geteuid() == 0:
        args += ["--unshare-user", "--uid", "1000", "--gid", "1000"]
    for path in system_paths():
        args += ["--ro-bind", path, path]
    env = dict(PATH=f"/tools/bin:{sys.prefix}/bin:{sys.base_prefix}/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin",
               HOME="/tmp", CODEX_HOME="/tmp",
               LD_LIBRARY_PATH=os.getenv("LD_LIBRARY_PATH", ""))
    isolated = _probe(*args, "--", "/bin/true", env=env) is not None
    add("bwrap", isolated, "命名空间及只读挂载探测通过。",
        "bwrap 无法创建角色隔离，请检查 PID、IPC、用户命名空间与只读挂载权限。")
    if isolated and cli:
        args += ["--ro-bind", str(cli), "/tools/bin/codex"]
        if resources.is_dir():
            args += ["--ro-bind", str(resources), "/tools/codex-resources"]
        helper = cli.with_name("codex-code-mode-host")
        if helper.exists():
            args += ["--ro-bind", str(helper), "/tools/bin/codex-code-mode-host"]
        add("codex-sandbox", _probe(*args, "--", "/tools/bin/codex", "--version", env=env) is not None,
            "Codex 在隔离目录中可以启动。",
            "Codex 无法在隔离目录启动。请将原生 CLI 而非外层包装脚本加入 PATH，保留配套 codex-resources。")


def windows_cli():
    """Use the native executable, including npm installs that put only a .cmd shim on PATH."""
    binary = os.environ.get("RSI_CODEX_BIN") or shutil.which("codex.exe")
    if binary:
        cli = Path(binary)
        return str(cli) if cli.is_file() and cli.suffix.lower() == ".exe" else None
    if os.environ.get("APPDATA"):
        npm = Path(os.environ["APPDATA"]) / "npm/node_modules/@openai/codex/node_modules/@openai"
        for path in npm.glob("codex-win32-*/vendor/*/bin/codex.exe"):
            if path.is_file():
                return str(path)
    return None


def _codex(add):
    windows = sys.platform == "win32"
    binary = windows_cli() if windows else shutil.which("codex")
    cli = Path(binary).resolve() if binary else None
    add("codex", cli is not None, "PATH 中可找到 Codex CLI。", "请安装 Codex CLI 并将其加入 PATH。")
    if cli:
        help_text = _probe(cli, "exec", "--help") or b""
        compatible = not windows or all(flag in help_text for flag in (b"--ignore-user-config", b"--no-subagents"))
        add("codex-exec", compatible and b"--output-schema" in help_text and
            _probe(cli, "exec", "resume", "--help") is not None,
            "支持 exec resume 与 --output-schema。", "请升级到支持 exec resume 和 --output-schema 的 CLI。")
        auth = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex") / "auth.json"
        try:
            ready = (auth.is_file() and os.access(auth, os.R_OK) and auth.stat().st_size > 0
                     and _probe(cli, "login", "status") is not None)
        except OSError:
            ready = False
        add("codex-auth", ready, "本机登录状态及认证文件可用。未验证远端账号或模型权限。",
            "请用 codex login 登录，确认 CODEX_HOME 下有可读取的 auth.json，单独的密钥环登录无法挂载。")
    if not windows:
        _sandbox(add, cli)


def _ascend(add):
    import npu

    prefixes = (Path(sys.prefix), Path(sys.base_prefix))
    add("training-python", all(not p.resolve().is_relative_to("/tmp") for p in prefixes),
        "Python 环境位于训练临时挂载目录之外。", "训练沙箱会重新挂载 /tmp，请使用该目录之外的 Python 环境。")
    root = os.geteuid() == 0
    add("root", root, "控制器具有 root 身份。", "请在已授权、支持隔离的容器中以 root 启动 Ascend 模式。")
    try:
        ctypes.CDLL("libseccomp.so.2")
    except OSError:
        add("seccomp", False, "", "请安装 libseccomp.so.2。")
    else:
        add("seccomp", True, "可加载 libseccomp.so.2。", "")
    if root:
        # Same child-only namespaces as the broker. No training mount or device access.
        isolated = _probe("/usr/bin/unshare", "--mount", "--ipc", "--net", "--pid", "--fork",
                          "--kill-child", "--mount-proc", sys.executable, "-IS", "-c",
                          "import os; os.chroot('/')")
        add("training-box", isolated is not None and os.access("/usr/bin/mount", os.X_OK),
            "训练命名空间及 chroot 探测通过。", "请检查 unshare、mount、chroot、网络和挂载命名空间权限。")
    home = os.getenv("ASCEND_HOME_PATH")
    add("cann", bool(home and Path(home).is_absolute() and Path(home).is_dir()),
        "CANN 安装目录存在。", "请加载 CANN 环境并设置 ASCEND_HOME_PATH 的绝对路径。")
    add("driver", Path("/usr/local/Ascend/driver").is_dir() and _probe("npu-smi", "info", timeout=30) is not None,
        "驱动目录及 npu-smi 可用。", "请挂载 Ascend 驱动并确认 npu-smi info 成功。")
    try:
        ids = npu.settings()
    except (KeyError, ValueError):
        add("devices", False, "", "请按分配顺序设置 ASCEND_RT_VISIBLE_DEVICES，需八个不同的十进制编号。")
    else:
        nodes = ["davinci_manager", "hisi_hdc", "devmm_svm", *("davinci" + i for i in ids)]
        missing = [name for name in nodes if not os.access(Path("/dev") / name, os.R_OK | os.W_OK)]
        add("devices", not missing, "设备顺序 " + ",".join(ids) + "。未申请设备或检查空闲。",
            "请检查 /dev 挂载及访问权限，缺少 " + ", ".join(missing))
        mapping = _probe("npu-smi", "info", "-m", timeout=30)
        try:
            boards = npu.board_ids(ids, (mapping or b"").decode(errors="replace"))
        except ValueError:
            add("topology", False, "", "请检查 npu-smi info -m。要求逻辑与物理 ID 一致且板卡映射唯一。")
        else:
            add("topology", True, f"按设备顺序对应板卡 {boards}。", "")
    # Import only, under the controller's interpreter. HCCL and SGD require the real preflight.
    env = dict(os.environ, PYTHONNOUSERSITE="1", PYTHONDONTWRITEBYTECODE="1")
    add("torch", _probe(sys.executable, "-c", "import torch, torch_npu", env=env, cwd="/", timeout=45) is not None,
        "可导入 torch 和 torch_npu。", "请检查当前 Python 的 torch、torch_npu 和 CANN 兼容性。")


def check(*, ascend=False, repo=None, assets=None, runs=None, min_free_gib=0):
    """Return checks in display order. An error means a required prerequisite failed."""
    rows = []

    def add(name, passed, success, remedy):
        rows.append(dict(name=name, level="ok" if passed else "error", message=success if passed else remedy))

    linux = sys.platform.startswith("linux")
    windows = sys.platform == "win32"
    if windows:
        add("windows", not ascend and assets is None, "Windows 原生 CLI，按角色复制输入。",
            "Windows 支持 local 或 ssh，无法挂载 --assets 或使用本机 Ascend 沙箱。")
    else:
        add("linux", linux, "Linux", "控制器需要 Linux 或 Windows。")
    add("python", sys.version_info >= (3, 10), sys.version.split()[0], "请使用 Python 3.10 或更高版本。")
    _skills(add)
    git = _probe("git", "--version") is not None
    add("git", git, "Git 可用。", "请安装 Git 并将其加入 PATH。")
    if git and repo is not None:
        _repository(add, repo)
    try:
        _paths(add, ascend, assets.resolve() if assets is not None else None,
               runs.resolve() if runs is not None else None, min_free_gib)
    except (OSError, RuntimeError):
        add("paths", False, "", "无法解析路径或查询可用空间，请检查挂载、软链接和权限。")
    if linux or windows:
        _codex(add)
        if linux and ascend:
            _ascend(add)
    return rows
