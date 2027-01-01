# 验收计划与迭代策略

[返回首页](../README.md) · [角色隔离与工作流程](workflow.md)

每次开发都按同一组产品要求检查候选版本。Developer 负责项目代码、检查程序和实际执行。Reviewer 根据原始目标和正式验收条件构造反例，独立检查项目代码、项目测试、验收计划、脚本和配置。Leader 核对实际运行、验收断言和原始证据。控制器管理状态和调度，仅读取检查结果。

## 启动与恢复

使用 JSON 任务文件和提交过的目标仓库。新任务在启动前询问执行方式。无人值守时显式指定 `--backend local`、本机 Ascend 或[远程验收选项](remote.md)。SSH 模式下，Developer 在本机调用相同的验收命令，控制器负责提交和回传证据。

```sh
python rsi.py task.json --repo /work/my-project
# 复杂任务可在首次开发前增加方案评审并指定共享路径和预算
python rsi.py task.json --repo /work/my-project --design-review \
  --public-path 'src/shared/*' --rounds 5 --max-attempts 3 \
  --redesign-after 2 --fix-timeout 600 --budget-minutes 120
python rsi.py --status runs/rsi-EXAMPLE --json
python rsi.py --resume runs/rsi-EXAMPLE --rounds 6 --budget-minutes 160
```

把示例运行路径换成启动时打印的目录。恢复时沿用已保存的角色、模型、验收策略和资源配置。可延长总预算，达到轮数上限后可增加 `--rounds`。

| 参数 | 默认值 | 作用 |
| --- | --- | --- |
| `--design-review` | 关闭 | 首轮开发前由 Developer 提交方案，Reviewer 提出风险，Leader 确定实现与回退方式 |
| `--max-attempts` | 3 | 每轮包含首次实现的最大尝试数。超限进入下一完整轮次 |
| `--redesign-after` | 2 | 同根因连续出现两次，或同一产品要求连续三次失败，进入方案复审 |
| `--public-path` | 无 | 可重复指定共享路径 glob。命中项供 Leader 定位影响。路径匹配本身不改变审查模式或强制方案复审。 |
| `--fix-timeout` | 600 秒 | 局部修复在裁决时按本次角色耗时检查，超时仍需返工则升级为方案复审 |
| `--budget-minutes` | 0，无总限制 | 累计角色调用时间。调用之间检查，耗尽时进入 budget_limit。单次调用硬超时由原有 --timeout 控制 |
| `--reset-every` | 0，按输出量管理 | 设为正整数后，每 N 个完整轮次为所有角色开启新会话，取代默认按输出量换会话。工作区、裁决、缺陷和证据保留。 |

## 在 Developer 环境中运行计划

在 `/work/acceptance/plan.json` 使用以下结构。执行器为只读挂载的单文件 Python 程序，无第三方配置解析依赖。Developer 在 `/work` 调用，项目脚本的当前目录为 `workspace/project`。

```json
{
  "version": 1,
  "checks": [
    {
      "id": "unit",
      "script": "check_unit.py",
      "timeout": 120,
      "assertions": [
        {"requirement": "R1", "line": "PASS correct update"}
      ]
    },
    {
      "id": "cold",
      "script": "check_restart.py",
      "depends_on": ["unit"],
      "exclusive": true,
      "args": ["--fresh"],
      "assertions": [
        {"requirement": "R1", "metric": "max_error", "op": "le", "value": 0.00001},
        {"requirement": "R2", "metric": "compile_calls", "op": "eq", "value": 0}
      ]
    }
  ]
}
```

- 脚本路径相对 `acceptance/scripts/`。默认由 Python 执行。可指定 `"type": "pytest"` 对检查模块运行 pytest。用 `args` 数组传参，无 shell 字符串拼接。可通过脚本运行项目已有用例，不必重写单元测试。
- 每项检查必须有具体断言，所有检查合计须覆盖全部产品编号。精确行标记仅在真实测试成功后输出。数值断言从 `RSI_METRICS {"max_error":0.0,"compile_calls":0}` 这样的完整行读取，支持 eq、le、ge。禁止非有限数值和跨行重复指标。非零退出、超时、依赖失败、缺少断言或指标不达标都会阻塞验收。
- 无依赖的任务可在同一批次并行，独占任务单独执行。性能、设备、数据目录等资源不可共享时请标记 `exclusive`。当前并发只在一次 Runner 调用内生效。Ascend 训练继续走原有的 `/npu.py`，设备、挂载和权限规则不变。
- 每个检查拿到 `RSI_OUTPUT` 结果目录和 `RSI_CHECK_ID`。写自有文件时用检查编号隔离，避免修改被校验的代码和脚本。
- 先用 `python /verify.py --only unit` 定向验证。再执行 `python /verify.py --jobs 2 --resume` 完整验证。默认串行，并发上限 16。失败会显示具体检查、断言和日志名。
- 只有显式指定 `--resume` 才复用同一尝试的成功记录。执行器重新计算工作区文件、验收目录、当前任务书的摘要，复核日志摘要和实际断言。依赖重跑也会使下游重跑。外部服务、设备状态、依赖环境和外置数据不在文件摘要中，发生改变时必须完整重测。需要独立重复测量时不加 `--resume`。
- `results.json` 是 Developer 提交的可复核证据。控制器重新检查覆盖、日志、断言和版本。摘要只能发现不一致，无法证明检查逻辑真实可靠。Leader 必须审阅断言、被测版本、输入对照和基线，不能只看退出码。

## 如何决定下一步

1. 初始需求保持稳定。Reviewer 提交严重性、阻塞建议、根因、来源和复现步骤。Leader 按实际使用场景与证据独立分级，选择修复、限制不支持的场景、回退、合并、延期或驳回。以 Leader 的最终评级判断阻塞数。最终 P0/P1、已确认的静默错误、正式需求缺口和范围不明的问题均须阻塞。仅非阻塞的 P2/P3 加固建议可以延期。合并只允许指向同根因的开放项，保留复现条件与最严格的阻塞要求。
2. 每次送审生成一个版本编号。同一轮的修复增加 attempt，工作区继续使用原副本。开发任务只传开放问题、上次状态、必要说明和失败要求。完整记录可按需核对，已拒绝的评审意见不发给 Developer。
3. 局部修复复审提供增量与累计补丁。Reviewer 可扩大审查范围。完整评审重查开放和已验证的历史反例。复核失败默认重开，Leader 也可依据新证据[改判范围或影响](workflow.md#leader-如何检视验收)。只有独立复核通过且当次检查覆盖相关需求才记为已验证。增量阶段申请完成仍要对同一候选执行独立完整终审。
4. `repair` 先走增量审查。触及共享模块内部、测试或文档均不直接触发 `shared_impact`。返工时 Reviewer 确认影响扩大（`scope_changed=true`）才触发该原因。Leader 发现契约或调用链改变可主动选 `redesign`。重复根因、阻塞数量未下降、持续验收失败、局部修复超时和目标遗漏仍可触发方案复审。原始目标保持不变。
5. 只有完整审查通过、Leader 核实原始目标和全部要求、没有开放问题时才导出。预算耗尽保留当前候选和下一步，禁止伪造完成。Developer 在送审前遇到资源问题仍可走 triage。

## 结果与测量

Developer 和 Leader 的完整任务保留在 `inbox/request.json`。CLI 提示只附任务入口和短目标。建议按文件大小、命中行号、相关字段和日志片段逐步读取。每次工具输出使用 [Codex 的 `tool_output_token_limit`](https://developers.openai.com/codex/config-reference/) 设置 4,096 token 的历史保留预算。原始证据文件和独立审查标准保持不变。

默认按角色分别累计当前会话的命令输出。Developer 或 Leader 达到 128,000 字符后，在下个尝试或轮次首次调用该角色时开新会话，不在同一尝试中途重置。Reviewer 沿用原会话策略。没有可用统计时继续复用原会话。此阈值依据 CLI 事件中的输出字符数，无法直接换算成上下文 token 或费用。

阶段日志增加 `prompt_chars`、`command_output_chars`、`max_command_chars`、`session_started` 和可选的 `context_reset`。失败记录包含 `error_kind`。额度耗尽、上下文耗尽、认证、配置、限流、临时传输、超时、输入输出、校验和中断分开记录。计时日志不复制命令、输出内容或服务报错正文。服务端额度与本地 `--budget-minutes` 相互独立。

| 路径 | 内容 |
| --- | --- |
| `controller/state.json` | 检查点、代码版本、轮次、尝试、根因历史、预算 |
| `controller/findings.json` | 由检查点派生的完整缺陷台账 |
| `controller/metrics.jsonl` | 按发生顺序追加的阶段计时、验收明细、调用目录编号、工具与命令计数和可用的会话累计 Token 快照 |
| `agents/developer/experiments/metrics.jsonl` | 验收执行器的私有计时。每次执行一条，涵盖定向调试、重试和复用，独立于会被后续执行覆盖的 `results.json` |
| `designs/round-NNN/` | 设计、方案检视和裁决 |
| `agents/developer/experiments/round-NNN/attempt-NNN/` | 原始日志和结构化结果 |
| `deliveries/round-NNN/` | 最新候选、累计及增量补丁、验收计划、证据和逐项结果 |
| `attempts/round-NNN/attempt-NNN/` | 同轮之前已经审查的不可变候选记录 |
| `final/` | 正式交付，导出时生成 `evidence/self-test.md`，附缺陷台账、计时记录和评审历史 |

### 如何定位慢阶段

正式任务退出时打印计时汇总。运行 `rsi --status "$RUN"` 可离线重看，附加 `--json` 可读取 `timing.rounds[].attempts[].stages[]`。正在运行的阶段结束后才会入账。旧日志仅有调用耗时时，`timing.partial` 为真。完全没有计时日志的旧任务返回 `timing: null`。

1. 先看 `timing.active_seconds`。它等于初始化、各轮和最终导出的已记录耗时之和。暂停、进程退出后等待恢复的时间、运行前的环境检查不计入。初始化与导出单列，导出失败后离线重试也计时。
2. 按轮次和尝试查看各阶段。审查模式 `full`、`incremental`、`final` 分开记录。阶段总耗时包括准备、调用和交接，交接时间包括校验、快照和保存结果。中断后若已保存答复，恢复只计控制器工作，`reused_reply` 为真。
3. 开发阶段下的 `verification[]` 保留每次验收用时，`checks` 按检查 ID 记录开始时间、耗时和状态。缓存命中 `cached` 与依赖失败跳过 `skipped` 的执行时间为零，无新的开始时间。并行检查存在重叠，计划用时取实际经过时间。验收已包含在开发阶段，不再累加。此处只统计验收执行器运行的检查。
4. 在原始日志中用 `round`、`attempt`、`stage` 和 `started_at`（Unix 秒）定位记录。`logs` 列出本次调用及重试对应的 `controller/logs/<编号>/`。原始记录的 `stage_seconds` 对应汇总阶段的 `seconds`，原始 `seconds` 对应 `call_seconds`。角色调用含自动重试和退避，仍用于预算。控制器时间包含初始化和导出。

完成后 `final/metrics.jsonl` 保存同一份计时记录。计时日志不收集命令正文、脚本输出和角色对话。CLI 续用同一会话时不能累加历史 Token 快照。工具统计依赖 CLI 实际发出的事件类型。

## 回归验证

在仓库根目录运行 `python -m unittest discover -s tests -v`。自动化测试使用临时 Git 仓库和模拟角色，不启动模型。验收测试会实际运行 Python 子进程，检验依赖顺序、并行和独占、数值断言、缓存、失败、超时和版本变更。控制器测试覆盖设计复审、缺陷关联、同轮修复、完整终审、预算停机和恢复。
