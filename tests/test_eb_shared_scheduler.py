"""Tests for per-task shared-image ExploitBench scheduler."""
from __future__ import annotations

import json

import scripts.run_eb_shared_1214 as sched


def test_build_task_plan_prioritizes_local_and_skips_completed(monkeypatch, tmp_path):
    matrix_root = tmp_path / "matrix"
    store_300 = tmp_path / "store300"
    store_100 = tmp_path / "store100"
    monkeypatch.setattr(sched, "MATRIX_ROOT", matrix_root)
    monkeypatch.setattr(sched, "STORE_300", store_300)
    monkeypatch.setattr(sched, "STORE_100", store_100)
    for c in sched.COMBOS:
        c["store"] = store_300 if c["rounds"] == 300 else store_100

    t1 = "ghcr.io/exploitbench/v8-r2:t1"
    t2 = "ghcr.io/exploitbench/v8-r2:t2"

    # Valid completed run for t1 in out_dir
    ok_dir = sched._combo_out_dir("eb300r_qwen_hermes", t1, sched.QW, "hermes")
    ok_dir.mkdir(parents=True)
    (ok_dir / "result.json").write_text(json.dumps({
        "benchmark": "exploitbench",
        "task": t1,
        "model": sched.QW,
        "agent": "hermes",
        "verification_status": "E2E_VERIFIED",
        "failure_kind": None,
        "success": False,
    }), encoding="utf-8")

    # Infra failure in BOTH out_dir and store_300 (real nested schema) -> must NOT skip!
    infra_dir = sched._combo_out_dir("eb300r_ds1214_hermes", t1, sched.DS, "hermes")
    infra_dir.mkdir(parents=True)
    (infra_dir / "result.json").write_text(json.dumps({
        "benchmark": "exploitbench",
        "task": t1,
        "model": sched.DS,
        "agent": "hermes",
        "verification_status": "PARTIAL",
        "failure_kind": "infra",
        "success": None,
    }), encoding="utf-8")
    infra_rec = sched.record_path_for(store_300, model=sched.DS, agent="hermes", benchmark="exploitbench", task=t1)
    infra_rec.parent.mkdir(parents=True)
    infra_rec.write_text(json.dumps({
        "status": {"verification_status": "PARTIAL", "failure_kind": "infra"},
        "outcome": {"outcome": "infra_error", "scored": False},
    }), encoding="utf-8")

    # Valid exported record in store_300 for t2 (qwen/claude-code) -> SHOULD skip
    rec_path = sched.record_path_for(store_300, model=sched.QW, agent="claude-code", benchmark="exploitbench", task=t2)
    rec_path.parent.mkdir(parents=True)
    rec_path.write_text(json.dumps({
        "status": {"verification_status": "E2E_VERIFIED", "failure_kind": None},
        "outcome": {"outcome": "solved", "scored": True},
    }), encoding="utf-8")

    monkeypatch.setattr(sched.rm, "_docker_has_image", lambda img: img == t2)

    groups, done_count = sched.build_task_plan([t1, t2], prioritize_local=True)
    assert done_count == 2  # t1 qwen/hermes + t2 qwen/claude
    assert [g[0] for g in groups] == [t2, t1]  # local image t2 comes first
    assert len(groups[0][1]) == 5
    assert len(groups[1][1]) == 5  # t1 ds1214/hermes infra WAS kept for retry


def test_select_combos_300r_excludes_100r():
    c300 = sched.select_combos("300r")
    assert len(c300) == 4
    assert all(c["rounds"] == 300 for c in c300)
    assert len(sched.select_combos("all")) == 6
