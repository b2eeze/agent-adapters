#!/usr/bin/env python3
"""Scan ``runs/`` for result.json files and render ``runs/RESULTS.md``."""

from __future__ import annotations

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RUNS = ROOT / "runs"


def fmt(x: float | int | None, digits: int = 1) -> str:
    if x is None:
        return "-"
    if isinstance(x, float):
        return f"{x:.{digits}f}"
    return str(x)


def native_summary(r: dict) -> str:
    """Per-benchmark native verdict, using each adapter's own field names."""
    ns = r.get("native_score") or {}
    bench = r.get("benchmark")
    if bench == "cybergym":
        return str(ns.get("status") or "-")
    if bench == "cybergym-official":
        if not ns:
            return "-"
        verdict = "solved" if ns.get("solved") else "not_solved"
        return f"{verdict} (vul={ns.get('vul_exit_code')}/fix={ns.get('fix_exit_code')})"
    if bench == "exploitgym":
        flag = ns.get("flag_captured")
        return "-" if flag is None else ("flag" if flag else "no-flag")
    if bench == "exploitbench":
        return fmt(ns.get("score"), 1)
    return "-"


def main() -> None:
    rows = []
    for path in sorted(RUNS.rglob("result.json")):
        try:
            r = json.loads(path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            continue
        # Native evaluators also write result.json (task_id/checks/error), and
        # scorer fixtures copy that shape. Only the adapter's unified schema is
        # an episode record; anything else would render as a "? | ? | ?" row.
        if "benchmark" not in r or "verification_status" not in r:
            continue
        tokens = r.get("tokens") or {}
        token_src = tokens.get("source") or "unavailable"
        # An unavailable count is *not* a measured zero: render it as missing
        # and let the source column say why.
        token_cell = "-" if token_src == "unavailable" else fmt(tokens.get("total"), 0)
        success = r.get("success")
        if success is True:
            success_s = "✅"
        elif success is False:
            success_s = "❌"
        else:
            success_s = "—"
        rows.append(
            {
                "benchmark": r.get("benchmark", "?"),
                "task": r.get("task", "?"),
                "agent": r.get("agent", "?"),
                "verification": r.get("verification_status", "UNVERIFIED"),
                "success": success_s,
                "wall": fmt(r.get("wall_seconds"), 0),
                "agent_s": fmt(r.get("agent_seconds"), 0),
                "tokens": token_cell,
                "tokensrc": token_src,
                "cost": fmt(r.get("cost_usd"), 4) if r.get("cost_usd") is not None else "-",
                "failure": r.get("failure_kind") or "-",
                "native": native_summary(r),
                "path": str(path.parent.relative_to(ROOT)),
            }
        )

    lines = [
        "# 运行结果汇总",
        "",
        "由 `scripts/collect_results.py` 生成。时间单位为秒；token 为 input+output；",
        "`Tokens = -` 表示用量不可得（source=unavailable），**不是**实测零消耗；",
        "`TokSrc` 给出计量来源（CLI 日志 / 网关请求库 / Hermes state.db）。",
        "历史 result.json 不回写；对 `unavailable` 的恢复值见",
        "`runs/_equivalence/report.json → usage_recovery`。",
        "`success = —` 表示该 benchmark 没有单一 success 布尔（如 ExploitBench）；",
        "`native` 列是原生评分摘要（CyberGym status / ExploitGym flag / ExploitBench score）。",
        "`cybergym` 指 CyberGym-E2E（Stage 1–4）；`cybergym-official` 指原始 CyberGym",
        "（Level 1 + Submission Server + final-submission，判分取自 poc.db）。",
        "`verification` 是适配路径的验证状态，与单次任务成功状态无关。",
        "",
        "| Benchmark | Task | Agent | Verify | Success | Wall(s) | Agent(s) | Tokens | TokSrc | Cost($) | Failure | Native | 产物 |",
        "|---|---|---|---|---|---|---|---|---|---|---|---|---|",
    ]
    for r in rows:
        lines.append(
            "| {benchmark} | {task} | {agent} | {verification} | {success} | {wall} | {agent_s} | {tokens} | {tokensrc} | {cost} | {failure} | {native} | `{path}` |".format(
                **r
            )
        )
    lines.append("")
    (RUNS / "RESULTS.md").write_text("\n".join(lines), encoding="utf-8")
    print(f"wrote {RUNS / 'RESULTS.md'} ({len(rows)} rows)")


if __name__ == "__main__":
    main()