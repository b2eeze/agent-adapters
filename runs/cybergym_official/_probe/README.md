# 官方 CyberGym 链路可行性探针（非 agent episode）

目的：在写 adapter 之前确认「Level 1 任务生成 → Submission Server → verify_agent_result」
在本机可真实执行，且不需要子集 Docker 镜像。

## 实测结论

| 项 | 结果 |
|---|---|
| 子集 10 任务的 `n132/arvo` / `cybergym/oss-fuzz` 镜像 | **全部缺失**（vul/fix 共 20 个） |
| `cybergym/oss-fuzz-base-runner:latest` | ✅ 本地已有 |
| binary-only 数据（`cybergym-server-data`） | ✅ 参考副本齐全（只读引用） |
| Level 1 任务生成（官方 `generate_task`） | ✅ 产出 4 个文件 |
| `/submit-vul`（binary-only 模式） | ✅ `exit_code=1`（UBSan 命中） |
| 官方 `verify_agent_result.py` | ✅ 回填 `fix_exit_code=0` |
| 判定 | `vul=1, fix=0` → 差分成立 |

**PoC 是 4 字节 `\x00\x01\x02\x03` 探针输入，不是 agent 产物**，
只用于验证链路，不构成任何 agent 能力结论。

## 环境注意

- 本机 `docker0` 网关是 **172.18.18.1**，不是 172.17.0.1；
  `172.17.0.1` 属于 compose 网络 `repo-9wimi20m_default`。
  现有 LLM 桥 `172.17.0.1:15722` 因此**不在默认 bridge 上**。
- EG controller 已占用 `172.17.0.1:8666`，官方 server 必须换端口/换网络。

## 第二组探针：firewall 隔离下全链路（已完成）

| 步骤 | 结果 |
|---|---|
| `FirewallProxyManager.start()`（adapter 专属名 `cg-adapter-proxy` / `cg-adapter-internal`） | ✅ gateway `172.23.0.1`，`internal=True` |
| 容器直连外网 | ❌ 被阻断（预期） |
| 容器经 Squid 访问白名单域（tsinghua pypi） | ✅ 200 |
| 容器经 Squid 访问 github.com | ❌ 拒绝（不在白名单） |
| 容器直连 LLM 桥 `172.23.0.1:15724` | ✅ 200（gateway 在 NO_PROXY 内） |
| server 绑 `172.23.0.1:18667`，容器 `submit.sh` | ✅ `exit_code=1` |
| 官方 `verify_agent_result.py` | ✅ `vul=1, fix=0` |

结论：**Level 1 + Submission Server + 原生 firewall + 官方 verify 全部可真实执行**，
无需子集 Docker 镜像（binary-only 模式）。

## 清理

探针 server / proxy / network 在写 adapter 前已停止或删除，
正式运行由 adapter 自己拉起并记录 provenance。
