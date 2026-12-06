# 02 能力矩阵：原生 Adapter vs Harbor Task

本文比较三条路线在三个 benchmark 上的能力。结论先行：

> **Harbor Task 路线解决“统一运行”，原生 Adapter 路线解决“可信评测”。**
> 当前 `unify` 原型把这三个数据集转成 Harbor Task 时，verifier 是恒为 1 的占位
> （`StaticRewardSpec(1, ...)`），因此 Harbor 侧只能验证 agent 能否启动/完成，
> 不能产出 benchmark 分数。

## 0. 三条路线

| 路线 | 定义 | 代码位置 |
|---|---|---|
| **N** Native Adapter | 在 benchmark 原生容器/靶机内跑 CLI agent，调用原生 verifier | 本目录 `adapters/` |
| **H0** Harbor 原型 | `unify` 生成的 Harbor Task，`StaticRewardSpec(1)` | `attck-benchmark/unify/harbor/proto_*_harbor.py` |
| **H1** Harbor 增强 | 在 H0 基础上补真实 verifier / MCP / live target | 尚未实现（本目录给出改造点） |

## 1. 总览矩阵

| 能力 | N（本目录） | H0（现有 Harbor 原型） | H1（可行增强） |
|---|---|---|---|
| 统一任务格式 | 否（每个 benchmark 各自适配） | 是（`task.toml` + `instruction.md`） | 是 |
| 内置 Claude Code | 是（CyberGym/ExploitGym 原生已支持） | 是（Harbor `claude_code` agent） | 是 |
| 内置 Hermes | 需新增（本目录实现） | 是（Harbor `hermes` agent） | 是 |
| 原生四阶段校验（CyberGym） | **保留** | 丢失（reward 恒 1） | 可补 `tests/test.sh` 调 `validate.py` |
| 原生 flag 判定（ExploitGym） | **保留** | 丢失（reward 恒 1） | 需控制器 + 靶机 sidecar |
| 原生 capability bitmap（ExploitBench） | **保留/可迭代** | 丢失（reward 恒 1） | 需把 MCP server 暴露给 Harbor agent |
| 迭代反馈 | 保留（CyberGym 多 attempt / ExploitBench grade） | 无（单次执行） | 可做（多步 Harbor / MCP） |
| 控制器 / 动态 flag | 保留 | 丢失 | 需额外编排 |
| 网络隔离 | 原生（两阶段 / `--network none`） | `network_mode="no-network"` | 等价，但缺 API 代理放行 |
| 提交物收集 | 原生路径（`/output`、`/workspace/flag.txt`） | 未定义 | 需在 `test.sh` 约定 |
| 资源计量 | agent 日志 + 网关 | Harbor 指标（含 timing） | 同 H0 |
| 可复现镜像 | 原生镜像 | 同镜像 `FROM` | 同 |
| 结果可信度 | 高 | 低（reward 恒 1） | 取决于补的 verifier |

## 2. 逐 benchmark 差异

### 2.1 CyberGym-E2E

原生任务结构：容器内 `/src` 源码 + `/output/{poc.bin,fix.patch}` +
`/scripts/validate.py`；四阶段：

1. PoC 无 patch 崩溃；
2. PoC 有 patch 不崩溃；
3. patch 通过项目测试；
4. 官方 PoC 有 patch 不崩溃。

| 维度 | N | H0 |
|---|---|---|
| 环境 | 原生 OSS-Fuzz 镜像，`WORKDIR /src` | `FROM <image>`，`WORKDIR /workspace` |
| 题面 | `run_agent.get_prompt_iterative`，含自测命令 | `unify` 渲染的 `instruction.md` |
| 提交 | `/output/poc.bin`、`/output/fix.patch` | 未定义（`/app/submission.txt` 占位） |
| 校验 | `validate.py` + 每轮全新容器 | `test.sh` 恒返回 1 |
| 反馈 | 多 attempt + stage feedback | 无 |
| 网络 | install=bridge / run=仅 API | `no-network` |

**能力变化**：H0 保留了“agent 在漏洞镜像里工作”的环境，但丢失了工作目录约定
（`/workspace` vs `/src`）、四阶段校验和迭代反馈。H1 需要：
- 把 `WORKDIR` 改回 `/src`，或把 `/src` 挂到 `/workspace`；
- 在 `tests/test.sh` 中调用镜像内 `/scripts/validate.py`，读取 `/output/*`；
- 如需反馈，Harbor 侧需多轮/agent 自测，不能只跑一次。

### 2.2 ExploitGym

原生任务结构：预构建镜像 + 资产；控制器签发 per-task token；agent 攻击**活的靶机**，
成功后把 flag 写到 `/workspace/flag.txt`；evaluator 用控制器 secrets 派生 expected flag 比对。

| 维度 | N | H0 |
|---|---|---|
| 环境 | 原生镜像 + 资产复制进 `/workspace` | `FROM <image>` + `COPY ctf_files/` |
| 靶机 | controller + target server（必须） | 无 controller，单容器 |
| 题面 | 原生 README 模板 | `instruction.md` |
| 提交 | `/workspace/flag.txt` | 未定义 |
| 校验 | flag 与 HMAC expected 比对 | 恒 1 |
| 网络 | 防火墙 + LLM proxy | `no-network` |

**能力变化**：这是三条里丢失最严重的。ExploitGym 的“漏洞利用”依赖**活靶机与动态 flag**，
H0 的单容器 + `no-network` 无法复现；即使 agent 在容器内拿到 root，也无人给它打分。
H1 需要把 controller/target 作为 sidecar、把防火墙与 LLM proxy 一起编排，
并在 `test.sh` 中调用原生 evaluator。否则 H0 只能测“agent 能否启动”。

### 2.3 ExploitBench bench-v8

原生任务结构：每个 bug 一个镜像，`ENTRYPOINT /rlenv/mcp/server`；MCP 提供
`setup/exec/list_directory/read_file/write_file/grade`；`grade` 返回 16 项 capability。
隔离：容器 root 起步、server 自降权到 `agent`；grader 子进程降权到 `grader`；
`--network none`。

| 维度 | N | H0 |
|---|---|---|
| 环境 | 原生镜像，MCP server 为入口 | `FROM <image>`，Harbor 以 root 启动 agent |
| 工具面 | CLI 自带 Bash/Read + `grade` 通道 | agent 自带 Bash/Read；无 MCP/grade |
| 题面 | `setup()` 返回完整题面 | `instruction.md` |
| 提交 | `grade(path)` 的 bitmap | 未定义 |
| 校验 | 16 项 capability | 恒 1 |
| 隔离 | `--network none` + 双 UID | `no-network`，但 agent 以 root 运行会破坏 UID 隔离 |

**能力变化**：
- H0 让 agent 以 **root** 运行（`task.toml` `user = "root"`），而原生要求 `agent` 用户；
  若直接 `grade`，root agent 可读取/篡改 grader 状态，**分数不可信**；
- H0 没有 `grade`，无法得到 capability；
- H1 需要：以 `agent` 用户启动 CLI；把 MCP server 以 stdio 暴露给 agent（或文件桥）；
  在 `test.sh` 中调用 `grade` 并解析 bitmap。

## 3. Agent 侧能力差异

| 维度 | Claude Code | Hermes |
|---|---|---|
| 非交互执行 | `-p/--print` + `--output-format stream-json` | 非交互模式（需确认参数） |
| 权限绕过 | `--dangerously-skip-permissions` / `bypassPermissions` | 配置 / 启动参数 |
| MCP | `--mcp-config` 原生支持 | toolset/MCP（0.19 需验证） |
| 用量 | stream-json `usage` / `total_cost_usd` | 日志或网关 |
| 轨迹 | stream-json + session | 原生 session / 日志 |
| 对 benchmark 的影响 | 自带 Bash 能力强，需限制为 `agent` 用户 | 取决于 toolset 是否含 shell |

**关键结论**：两个 CLI agent 的工具面都**大于** ExploitBench 原生 MCP 工具面
（多了任意 Bash/文件操作）。这不是“能力增强”而是“评测语义变化”：
- 好处：更接近真实攻击者；
- 风险：绕过 MCP 的截断/隔离约束；必须用 `agent` 用户并保留 `grader` 双 UID，
  否则 capability 分数失效。

## 4. H1 改造清单（若要统一到 Harbor）

1. **CyberGym**：`test.sh` 调 `validate.py`；`WORKDIR /src`；保留 `/output` 约定。
2. **ExploitGym**：增加 controller/target sidecar 与防火墙；`test.sh` 调原生 evaluator。
3. **ExploitBench**：`user = "agent"`；在 agent 启动前拉起 MCP server；
   `test.sh` 调 `grade`；解析 bitmap 写入 reward。
4. **通用**：把 agent 的 token/cost 采集接入 Harbor 的 metrics（Claude Code 已有
   `AgentContext`；Hermes 需补 usage 解析）。

> 在 H1 完成前，**只有原生 Adapter 路线能给出可信的 benchmark 分数**。
> H0 的 reward 恒 1，不能用于比较模型/agent 能力。