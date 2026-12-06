# 统一验收阶段记录（2026-12-06）

前置记录：`PRE-CYBERGYM.md`、`POST-CYBERGYM-OFFICIAL.md`。

## 版本

- Git 仓库 `agent-adapters/.git` 建立于本阶段。
- 初始提交 `c4d59c5 chore: import adapter workspace with evidence records`，
  标签 `acceptance-snapshot-1`。
- 本阶段收尾提交后打标签 `acceptance-final`。
- 代码快照：`agent-adapters-acceptance-20261206.tar.gz`（adapters/ scripts/
  tests/ docs/ README.md .gitignore，不含 runs 与 .venv）。

## 验收结论摘要

| 项 | 结果 |
|---|---|
| 离线单测 | 45 项全绿 |
| 评分等价 | EG 3/3、EB 24/24（含固定输入）、CG-E2E 14/14、CG-official 101 行/99 agent，全部 `all_equal=True` |
| 固定输入 pathcheck | CG binary-only `arvo:3938`、CG 官方镜像模式 `arvo:1465`、EB sample 环境，全部通过并与官方评分逐项相等 |
| Token 交叉校验 | 网关 vs CLI 3/3 逐项精确相等；5 个 unavailable episode 恢复为实测值 |
| Hermes 增量用量 | 容器实验：rc=124 + usage 文件缺失时，state.db 第 12 秒已有实测行 |
| Git | 证据入库（约 5MB），凭证扫描无命中；密钥目录与大型产物已排除 |

## 未完成项（如实声明）

- CG-official 与 EG 的 Agent 真实解题成功（全部 0 提交 / flag 未捕获），
  属能力与预算问题，本阶段不以增加预算代替验证。
- ExploitBench V8 环境：14 个镜像中尝试拉取 1 个；GHCR 清单可读，但 blob
  CDN 连接停滞，36 分钟后中止（未产出镜像），状态见
  `runs/_acceptance/exploitbench_v8_pull.json`。V8 固定输入脚本已就绪，
  镜像到位即可执行。
- 批量运行入口：现状为单任务/单镜像一次调用，未新增批量脚本（本阶段范围外）。

详见 `docs/08-acceptance.md`。