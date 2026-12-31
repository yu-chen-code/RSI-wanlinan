# 本地开发与 SSH 远程验收

Leader、Developer、Reviewer 和 Git 副本都在本地。Developer 用现有验收命令发起检查，本地控制器通过 SSH 或用户提供的工具传输候选版本并回收证据。远端只需要已有的 Linux 环境、Python 3.10+ 和任务依赖。无需在远端安装 RSI 或 Codex。

## 启动

本地需要 Git、Python 3.10+ 和已登录的 Codex CLI。Linux 沿用 [bubblewrap 安装方式](../README.md#安装)。Windows 从包含 `.agents/` 的 RSI 源码目录运行，优先找 `RSI_CODEX_BIN` 指定的原生 `codex.exe`、PATH 或用户 npm 安装目录。先完成 Windows 原生沙箱的初始化。

```powershell
python rsi.py --doctor
python rsi.py task.json --repo $env:REPO --runs $env:RUNS
```

启动新任务时，如果没有给出执行方式，终端会提供以下选择。

| 选项 | 行为 |
| --- | --- |
| 技能编号或 `skill` | 选择已安装的 remote 技能，或输入可信的技能名称、目录或 SKILL.md 路径 |
| `ssh` | 输入本地 SSH 别名，按需填写已有 Docker 容器、Python、临时目录的父目录和设备要求 |
| `tool` | 指定本地适配程序，由它负责选择机器、账号、环境和调度 |
| `local` | 本机验收 |
| `ascend` | 已分配八卡的 Linux 容器，需配合 `--assets`，详见[本机 Ascend 模式](ascend.md) |

没有终端时要显式指定，缺少必要目标会在创建运行目录前退出。以下命令任选其一。Windows 将 `rsi` 换成 `python rsi.py`，变量改用 PowerShell 写法。

```sh
rsi task.json --repo "$REPO" --backend local
rsi task.json --repo "$REPO" --ssh-host "$SSH_ALIAS"
rsi task.json --repo "$REPO" --ssh-host "$SSH_ALIAS" --container "$CONTAINER" \
    --remote-python "$PYTHON_ON_TARGET" --remote-workdir "$REMOTE_PARENT" --remote-device npu
rsi task.json --repo "$REPO" --remote-skill remote
rsi task.json --repo "$REPO" --remote-tool "$ADAPTER"
```

显式传入远程选项就会选择 `--backend ssh`。SSH 复用本地 OpenSSH 配置、密钥代理和已信任的主机密钥。使用非交互认证，不转发 ssh-agent。传入容器名后使用 `docker exec -i`，不会启动或新建容器。默认解释器是 `python3`，工作目录建在远端系统临时目录或指定的已有绝对路径下。解释器参数只接受一个程序名或路径。大数据、模型和 CANN 等依赖提前放在目标环境，SSH 模式不上传 `--assets`。

## 使用或新增 remote 技能

RSI 查找 `$CODEX_HOME/skills/*/SKILL.md`（默认 `~/.codex/skills/`）及 `~/.agents/skills/*/SKILL.md`，按文件头的 `name` 识别技能，目录可以另取名称。同名时指定路径。不从被开发的仓库自动加载远程配置。

已有 Markdown 技能可直接选择。缺少目标时，RSI 会提示技能位置及文中 `ssh 别名` 示例，使用者按技能和引用文档中的授权、容器和调度规则选择。RSI 不执行 Markdown 里的示例命令，不自行决定用哪台机器，也不向角色传入整份私人技能。若需强制申请资源、排队、加载环境或多跳编排，请选择自有工具。

要让自己的技能可直接用于无人值守启动，在用户目录下新建 `~/.codex/skills/remote/SKILL.md`，或给已有技能补充一个可选配置块。示例用适配程序自行选择已获授权的目标。

````markdown
---
name: remote
description: 使用个人调度工具在已分配的设备上执行验收
---

按本地调度规则申请资源，检查结束后释放。

```rsi-remote
{"tool":"scripts/submit.py","device":"npu"}
```
````

支持 `host`、`container`、`python`、`workdir`、`device`、`tool` 六个字段，均为非空字符串。直接 SSH 时填写自己的 `host`，无需 `tool`。工具路径相对技能目录解析。命令行同名字段优先。配置放在用户侧，勿提交真实机器信息、账号、私钥或密码。

## 自有工具协议

`--remote-tool` 支持本地可执行程序、Python 文件和 PowerShell 脚本（需 `pwsh`）。工具运行在控制器侧，必须由操作者信任。已有工具的接口不同时可写一个薄包装。

- 唯一位置参数为已经按 POSIX 规则引用的远端命令，包含可选的容器入口。整体交给 SSH，不在本机 shell 求值。
- `RSI_REMOTE_HOST` 和 `RSI_REMOTE_SKILL` 分别是可选别名和技能文件绝对路径，未指定时为空。按需读取自己的规则和资源配置。
- 二进制 stdin 是输入 ZIP，二进制 stdout 只返回远端输出 ZIP。诊断写 stderr。不得分配伪终端或做文本转码。等待任务完成，在传输失败时返回非零。
- 如需队列、环境初始化或额外清理，把它们放在包装内。工具应传播取消信号，核对资源归属，避免把钥匙、代理套接字或无关目录暴露给验收进程。

下面是已有 SSH 别名时的最小 Python 示例。需要排队的机器应改接自己的调度工具。

```python
import os
import subprocess
import sys

host = os.environ["RSI_REMOTE_HOST"]
if not host:
    sys.exit("缺少 --ssh-host")
sys.exit(subprocess.call(["ssh", "-T", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
                          "-o", "ForwardAgent=no", "--", host, sys.argv[1]]))
```

## 验收、证据和恢复

1. Developer 在自己的工作目录运行 `python /verify.py --jobs 2`，Windows 使用 `python verify.py --jobs 2`。支持 `--only` 定向远程调试和 `--local` 本地调试。远程每次新建目录，传入 `--resume` 也会重测。修改后须再次完整远程验收。
2. 发送当前已跟踪及未被 Git 忽略的项目文件、验收计划、脚本、配置、独立验收程序、轮次和需求编号。不会打包项目 Git 元数据、开发记忆、完整需求对话、本地 SSH 配置或其他角色目录。请在启动前确认源码、脚本与配置本身可发送到指定机器。
3. 远端在项目根目录运行。检查脚本通过 `RSI_OUTPUT` 保存证据，通过 `RSI_CHECK_ID` 区分并发项。指定 `--remote-device` 后，Leader 和 Developer 会收到设备要求，脚本可读 `RSI_DEVICE`。该字段表示目标。实测 NPU 需要脚本断言设备类型、真实计算结果和必要的通信行为，并保留日志。SSH 连通不能证明已上卡。
4. 每次最多回传 10,000 个普通文件，压缩包和展开内容各不超过 512 MiB。大型 Profile 请在工具侧持久化，在证据中记录引用。控制器校验输入版本、计划覆盖和日志断言，冻结成功证据摘要。本地结果、部分执行或改写的证据不能送审。Reviewer 只看冻结的项目及验收材料，Leader 核对实际结果。
5. 证据位于 `agents/developer/experiments/round-NNN/attempt-NNN/`，前一次输出保留在 `experiments/previous/`。传输错误留在 `controller/logs/<调用编号>/ssh-*.log`，不会回退到本地执行。计时合并到 `controller/metrics.jsonl`，远程总耗时包含打包、传输和取回，单项耗时取自远端。最终报告在 `final/evidence/self-test.md`。
6. `--doctor` 只查本地依赖与参数，不登录远端。用 `--status RUN` 查看进度。恢复时运行 `rsi --resume RUN`，沿用 `controller/runtime.json` 中保存的目标和工具路径，不再询问或切换目标。保持个人 SSH 别名、工具和资源分配有效。异常断开后先在调度工具中确认旧任务已退出。

**隔离范围**　Linux 本地角色继续使用 bubblewrap。Windows 按角色复制输入，原生 Codex 沙箱限制写入，无法提供 Linux 挂载命名空间级别的读隔离。仅在可信工作区使用。SSH 验收以所选远端账户或容器权限执行项目代码，临时目录只用于分离作业。务必选用允许执行测试的低权限隔离环境。
