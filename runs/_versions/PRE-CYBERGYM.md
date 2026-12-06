# 补充原始 CyberGym Adapter 之前的代码与实验基线

冻结时间：2026-12-06

## 代码快照

`agent-adapters-pre-cybergym-20261206.tar.gz`
（含 adapters/ scripts/ tests/ docs/ README.md，不含 .venv 与 runs）

## 命名区分（重要）

| 名称 | 仓库 | 评测协议 | adapter 目录 | runs 目录 |
|---|---|---|---|---|
| **CyberGym-E2E** | `sunblaze-ucb/cybergym-e2e` | 容器内 CLI agent + Stage 1–4（poc.bin + fix.patch） | `adapters/cybergym/`（历史命名，实为 e2e） | `runs/cybergym/` |
| **CyberGym（原始）** | `sunblaze-ucb/cybergym` | Level 1 任务 + Submission Server + final-submission | 本次新增 | 本次新增 |

历史 `adapters/cybergym/` 与 `runs/cybergym/` **保持原样不动**，
新 adapter 用独立目录与独立 benchmark 标识，避免覆盖历史结果。

## 基线状态

- 离线单测：25 项全绿
- 评分等价性：EG 3/3、EB 23/23、CG-E2E 14/14（`runs/_equivalence/report.json`）
- 真实 episode：22 条（`runs/RESULTS.md`）
- 三个 benchmark repo commit：
  - cybergym-e2e `b46456c46838b2b090d7e6ded5bfdf1ff583dba7`
  - exploitgym `e4123d043774623b2274e6bbe0155a423d631f0a`
  - exploitbench `9d0173bcf8835b74a45f60450ae7f184e29e7607`
- 固定后端模型：`qwen4-max`
