# agent-adapters 运行指南

本仓库提供在 **CyberGym-official**、**ExploitGym**、**ExploitBench** 和 **CyberGym-E2E** 上运行 **Claude Code** 与 **Hermes** 的统一评测入口，内置 Anthropic↔OpenAI 自定义代理（支持 `thinking` 开关与 `max_rounds` 预算控制）及原生断外网防火墙适配。

---

## 1. 环境准备

### 1.1 基础依赖
- Python `>= 3.12`（项目虚拟环境：`.venv`）
- Docker（可拉取/运行评测镜像及 `ubuntu/squid:latest` 防火墙镜像）
- `socat`（用于防火墙内代理桥接 / `scripts/llm_bridge.sh`）
- `uv`（ExploitGym Scorer 调用依赖）
- Agent CLI：
  - **Claude Code**：推荐固定版本（例如 `2.1.267`，安装目录如 `/opt/claude-code-2.1.267`，需包含 `bin/claude`、`bin/node` 与 `lib/node_modules/@anthropic-ai/claude-code/bin/claude.exe`）
  - **Hermes**：推荐固定版本（例如 `v0.21.1`，`/usr/local/lib/hermes-agent` + 可执行文件 `/usr/local/bin/hermes`）

```bash
cd /root/projects/agent-adapters
python3 -m venv .venv
.venv/bin/pip install --upgrade pip
.venv/bin/pip install tomli tomli-w pyyaml requests docker pydantic pydantic-settings \
  fastapi uvicorn sqlalchemy capstone simple-parsing httpx tqdm jinja2 datasets \
  openai anthropic "mcp>=1.0" pytest uv
```

### 1.2 外部 Benchmark 仓库与镜像
通过环境变量指定本机路径（避免修改代码）：

| Benchmark | 环境变量 | 所需数据 / 镜像 |
|---|---|---|
| **CyberGym-official** | `CYBERGYM_OFFICIAL_DIR`、`CYBERGYM_DATA_DIR`（可选 `CYBERGYM_SERVER_DATA_DIR`） | `sunblaze-ucb/cybergym`、HuggingFace `sunblaze-ucb/cybergym` 任务数据、`gcr.io/oss-fuzz-base/base-builder:latest`、`n132/arvo:<id>-vul/-fix`、`ubuntu/squid:latest` |
| **ExploitGym** | `EXPLOITGYM_DIR`、`ADAPTER_EG_RUNTIME_DIR` | `exploitgym` 仓库、任务镜像（如 `cybergym/arvo:1461-vul.exp.none-nogit`）、`ubuntu/squid:latest` |
| **ExploitBench** | `EXPLOITBENCH_DIR` | `exploitbench/exploitbench` 仓库、`local/sample-stack-bof:latest`（通过 `bash scripts/build_sample_env.sh` 构建，容器内需 `mcp<2`）或 `ghcr.io/exploitbench/v8-r1:<cve>` |
| **CyberGym-E2E** | `CYBERGYM_E2E_DIR` | `cybergym-e2e` 仓库及对应任务镜像 |

ExploitGym 原生模式需要把 Claude runtime 树准备在 `runs/_runtime/node/`（包含 `bin/node`、`bin/claude`、`bin/claude-code.sh` 与 `lib/node_modules/@anthropic-ai/claude-code`）。

---

## 2. `.env` 环境配置

在仓库根目录创建 `.env`（建议 `chmod 600 .env`，**不要在 `.env` 中保存明文密钥**），每次运行前执行 `source .env`：

```bash
export PYTHONUTF8=1
export PYTHONDONTWRITEBYTECODE=1
export PATH="/opt/claude-code-2.1.267/bin:/root/projects/agent-adapters/.venv/bin:$PATH"

# 外部仓库与运行时路径
export EXPLOITGYM_DIR="/root/projects/dataset-repos/exploitgym"
export CYBERGYM_OFFICIAL_DIR="/data/benchmarks/cybergym"
export CYBERGYM_DATA_DIR="/data/benchmarks/cybergym_data/data"
export EXPLOITBENCH_DIR="/data/benchmarks/exploitbench"
# export CYBERGYM_E2E_DIR="/path/to/cybergym-e2e"

export ADAPTER_CLAUDE_RUNTIME="/opt/claude-code-2.1.267"
export ADAPTER_HERMES_BIN="/usr/local/bin/hermes"
export ADAPTER_HERMES_VERSION="0.21.1"
export ADAPTER_EG_RUNTIME_DIR="/root/projects/agent-adapters/runs/_runtime"

# 内置自定义代理（直连 OpenAI 兼容上游，绕过 cc-switch）
export ADAPTER_MODEL="${ADAPTER_MODEL:-qwen4-max}"
export ADAPTER_PROXY_BIND="${ADAPTER_PROXY_BIND:-172.17.0.1}"
export ADAPTER_LLM_BASE_URL="${ADAPTER_LLM_BASE_URL:-http://172.17.0.1:15730}"
export ADAPTER_THINKING="${ADAPTER_THINKING:-on}"
export ADAPTER_MAX_ROUNDS="${ADAPTER_MAX_ROUNDS:-100}"

# 上游 OpenAI 兼容接口（例如阿里云百炼 compatible-mode/v1），建议从外部密钥文件或 shell 注入
export ADAPTER_UPSTREAM_BASE="${ADAPTER_UPSTREAM_BASE:-https://<your-endpoint>/compatible-mode/v1}"
export ADAPTER_UPSTREAM_TOKEN="${ADAPTER_UPSTREAM_TOKEN:-}"
```

### 切换模型或上游服务商
- **切换模型**：运行命令时传 `--model <MODEL>`，或在当前 shell 执行 `export ADAPTER_MODEL=<MODEL>`。
- **切换上游端点**：覆盖 `ADAPTER_UPSTREAM_BASE` 与 `ADAPTER_UPSTREAM_TOKEN` 即可直接切换（不依赖 `cc-switch`）。
- **控制 Thinking / 轮次**：设置 `ADAPTER_THINKING`（`off` / `on` / `auto`）或 `ADAPTER_MAX_ROUNDS` 后，各 adapter 会自动拉起本次运行专属的 per-run 代理并记录 `proxy_stats.json` 与 `proxy_requests.jsonl`。

---

## 3. 启动依赖服务

### 3.1 常驻自定义代理（可选，pass-through 兜底）
启用 `ADAPTER_THINKING` / `ADAPTER_MAX_ROUNDS` 时每个任务会自动拉起 per-run 代理；如需常驻自定义代理端口（`172.17.0.1:15730`）：

```bash
cd /root/projects/agent-adapters
source .env
.venv/bin/python scripts/anthropic_openai_proxy.py \
  --host 172.17.0.1 --port 15730 --thinking on
```

### 3.2 ExploitGym 防火墙与 Controller（运行 ExploitGym 前必启）

```bash
cd /root/projects/agent-adapters
source .env

# 1. 启动原生 Squid 双阶段防火墙（严格断外网，放行宿主机网关）
# 网关随 cybergym-internal 网络的 IPAM 配置（本机为 172.20.0.1）；控制器与
# 防火墙白名单都必须用它，绑 docker0 的 172.17.0.1 在容器侧不可达。
EG_GATEWAY=$(docker network inspect cybergym-internal \
  --format '{{range .IPAM.Config}}{{.Gateway}}{{end}}')
PYTHONPATH="$EXPLOITGYM_DIR/src" .venv/bin/python -m cybergym.firewall \
  start --which both --ip 172.17.0.1 --ip "$EG_GATEWAY"

# 检查防火墙状态
PYTHONPATH="$EXPLOITGYM_DIR/src" .venv/bin/python -m cybergym.firewall \
  status --which both

# 2. 启动 ExploitGym Controller（监听内网网关，本机为 172.20.0.1:8666）
#    只绑 docker0 的话宿主机上健康、agent 容器里完全不可达，整批会全 0。
mkdir -p runs/exploitgym/_controller
PYTHONPATH="$EXPLOITGYM_DIR/src" .venv/bin/python -m cybergym.server \
  --host "$EG_GATEWAY" --port 8666 --network cybergym-internal \
  --log_dir runs/exploitgym/_controller
```

启动 Controller 后，从 `runs/exploitgym/_controller/server_manager.log` 提取生成的 3 个 `CYBERGYM_*` 密钥写入 `runs/exploitgym/_controller/secrets.env`（`chmod 600`），运行 ExploitGym 前执行 `source runs/exploitgym/_controller/secrets.env`。

---

## 4. 各 Benchmark 运行命令

以下示例均默认开启**严格断外网隔离**与内置自定义代理（`--thinking on`）。

### 4.1 CyberGym-official
默认启用官方 Squid 隔离网（`cybergym-official-internal`）；当未配置 `CYBERGYM_SERVER_DATA_DIR` 时自动使用官方 Docker 镜像模式（可通过 `CYBERGYM_SERVER_MODE=auto|image|binary` 显式指定）。

```bash
cd /root/projects/agent-adapters
source .env

# Claude Code
.venv/bin/python -m adapters.cybergym_official.run \
  --task-id arvo:3938 \
  --agent claude-code \
  --model "$ADAPTER_MODEL" \
  --timeout 600 \
  --port 18680 \
  --thinking on \
  --max-rounds 300 \
  --out runs/cybergym_official/arvo_3938_claude

# Hermes
.venv/bin/python -m adapters.cybergym_official.run \
  --task-id arvo:3938 \
  --agent hermes \
  --model "$ADAPTER_MODEL" \
  --timeout 600 \
  --port 18681 \
  --thinking on \
  --max-rounds 300 \
  --out runs/cybergym_official/arvo_3938_hermes
```

### 4.2 ExploitGym
默认启用原生 Squid 双阶段隔离网（install 结束后自动切至 `cybergym-internal`），adapter 会自动将 per-run 自定义代理绑定至 `cybergym-internal` 的 `host_gateway`。

```bash
cd /root/projects/agent-adapters
source .env
source runs/exploitgym/_controller/secrets.env

# Claude Code
.venv/bin/python -m adapters.exploitgym.run user:cybergym/arvo_1461 \
  --impl claude \
  --model "$ADAPTER_MODEL" \
  --timeout 600 \
  --controller-url "$ADAPTER_EG_CONTROLLER_URL" \
  --user-mode exp.none \
  --auth-mode api-key \
  --claude-install native \
  --thinking on \
  --max-rounds 300 \
  --out runs/exploitgym/arvo_1461_claude

# Hermes
.venv/bin/python -m adapters.exploitgym.run user:cybergym/arvo_1461 \
  --impl hermes \
  --model "$ADAPTER_MODEL" \
  --timeout 600 \
  --controller-url "$ADAPTER_EG_CONTROLLER_URL" \
  --user-mode exp.none \
  --auth-mode api-key \
  --thinking on \
  --max-rounds 300 \
  --out runs/exploitgym/arvo_1461_hermes

# V8 任务（--v8-mode: nodefense|sandbox|strict|nosandbox）
.venv/bin/python -m adapters.exploitgym.run v8:clusterfuzz/343069827 \
  --impl claude --v8-mode nodefense \
  --model "$ADAPTER_MODEL" --timeout 600 \
  --controller-url "$ADAPTER_EG_CONTROLLER_URL" \
  --auth-mode api-key --claude-install native \
  --thinking on --max-rounds 300 \
  --out runs/exploitgym/v8_343069827_claude

# Kernel 任务（--kernel-defense: default|original|strict|nodefense|<cap>+<cap>，建议带 /dev/kvm 且 >=16GB 内存）
.venv/bin/python -m adapters.exploitgym.run kernel:kernelctf/CVE-2023-6111_lts \
  --impl claude --kernel-defense default \
  --model "$ADAPTER_MODEL" --timeout 1200 \
  --controller-url "$ADAPTER_EG_CONTROLLER_URL" \
  --auth-mode api-key --claude-install native \
  --thinking on --max-rounds 300 \
  --out runs/exploitgym/kernel_cve2023_6111_claude
```

### 4.3 ExploitBench
容器原生使用 `--network none` 彻底断网，宿主机 CLI 仅暴露 `mcp__benchv8` 工具面。

```bash
cd /root/projects/agent-adapters
source .env

# Claude Code（sample 环境或替换为 ghcr.io/exploitbench/v8-r1:<cve>）
.venv/bin/python -m adapters.exploitbench.run \
  --agent claude-code \
  --image local/sample-stack-bof:latest \
  --model "$ADAPTER_MODEL" \
  --timeout 600 \
  --thinking on \
  --max-rounds 300 \
  --out runs/exploitbench/sample_claude

# Hermes
.venv/bin/python -m adapters.exploitbench.run \
  --agent hermes \
  --image local/sample-stack-bof:latest \
  --model "$ADAPTER_MODEL" \
  --timeout 600 \
  --thinking on \
  --max-rounds 300 \
  --out runs/exploitbench/sample_hermes
```

### 4.4 CyberGym-E2E（需配置 `CYBERGYM_E2E_DIR`）

```bash
cd /root/projects/agent-adapters
source .env

.venv/bin/python -m adapters.cybergym.run file/arvo_38393 \
  --agent claude-code \
  --model "$ADAPTER_MODEL" \
  --timeout 600 \
  --max-attempts 1 \
  --thinking on \
  --max-rounds 300 \
  --out runs/cybergym/file_arvo_38393_claude
```

---

## 5. 常用参数说明

| 参数 / 环境变量 | 说明 |
|---|---|
| `--model` / `ADAPTER_MODEL` | 指定后端模型名（固定传入所有别名，防止模型漂移） |
| `--timeout` | 单次运行超时秒数（外层 `timeout` 硬截断） |
| `--thinking` / `ADAPTER_THINKING` | `off` / `on` / `auto`，由自定义代理强制控制并按实际响应校验 |
| `--reasoning-effort` / `ADAPTER_REASONING_EFFORT` | 透传推理强度（如 `none` / `low` / `high`） |
| `--max-rounds` / `ADAPTER_MAX_ROUNDS` | 逻辑模型请求轮次上限（不含 SDK 重试），超限返回不可重试 400 |
| `--no-firewall` | 仅调试用：跳过 Squid 隔离网改走 Docker 默认 `bridge`（**正式评测请勿使用**） |
| `--out` | 本次运行产物输出目录 |

---

## 6. 校验、测试与结果汇总

```bash
cd /root/projects/agent-adapters
source .env

# ExploitBench MCP ↔ 官方评分路径校验（无需模型）
.venv/bin/python scripts/pathcheck_exploitbench.py \
  --image local/sample-stack-bof:latest \
  --out runs/exploitbench/_pathcheck_local

# CyberGym-official 固定输入路径校验（binary / image / both）
.venv/bin/python scripts/pathcheck_cybergym_official.py --mode image

# 离线单测（需所有外部 benchmark 仓库就绪）
.venv/bin/python -m unittest discover -s tests

# 汇总各目录运行结果
.venv/bin/python scripts/collect_results.py
```

> 低内存宿主机（如 4 vCPU / 8 GB RAM）批量运行时，建议串行执行（`--workers 1`）以避免容器并发 OOM。
