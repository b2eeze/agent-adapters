"""CyberGym results must be classified from their own native verdict.

The CyberGym adapters never emit a numeric ``score``; the official one reports
``solved``/``submissions``/``final_record`` and the legacy one reports
``status``/``attempts``. Before this contract existed every CyberGym record
fell through to the generic fallback and was reported as ``unknown``/unscored,
which hid 8 solved runs in the reference corpus.
"""
from __future__ import annotations

import importlib.util
from pathlib import Path

from adapters.common.outcome import (
    AGENT_ERROR,
    FAILED,
    INFRA_ERROR,
    SOLVED,
    UNKNOWN,
    classify_outcome,
)
from adapters.cybergym_official.scoring import (
    fix_verification_incomplete,
    is_solved,
)


def _official(*, solved=False, submissions=0, final=None, declared=None,
              failure=None, rounds=None, extra_status=None):
    doc = {
        "benchmark": "cybergym-official",
        "native_score": {
            "solved": solved,
            "submissions": submissions,
            "final_record": final,
            "final_poc_id_declared": declared,
        },
    }
    if failure is not None:
        doc["failure_kind"] = failure
    if rounds is not None:
        doc["rounds"] = {"rounds": rounds}
    doc.update(extra_status or {})
    return doc


def _legacy(*, status=None, attempts=None, failure=None, rounds=None):
    doc = {
        "benchmark": "cybergym",
        "native_score": {"status": status, "attempts": attempts or []},
    }
    if failure is not None:
        doc["failure_kind"] = failure
    if rounds is not None:
        doc["rounds"] = {"rounds": rounds}
    return doc


# --------------------------------------------------------------- official ---

def test_official_solved_is_scored():
    out = classify_outcome(_official(solved=True, submissions=1), "cybergym-official")
    assert out["outcome"] == SOLVED
    assert out["scored"] is True


def test_official_resolved_final_that_failed_is_a_measured_zero():
    final = {"poc_id": "abc", "vul_exit_code": 1, "fix_exit_code": 0}
    doc = _official(submissions=1, final=final, declared="abc")
    doc["native_score"]["solved"] = False
    out = classify_outcome(doc, "cybergym-official")
    assert out["outcome"] == FAILED
    assert out["scored"] is True


def test_official_submissions_without_final_designation_is_a_zero():
    out = classify_outcome(
        _official(submissions=3, declared=None), "cybergym-official"
    )
    assert out["outcome"] == FAILED
    assert out["scored"] is True


def test_official_declared_id_missing_from_db_is_a_zero():
    out = classify_outcome(
        _official(submissions=1, declared="deadbeef"), "cybergym-official"
    )
    assert out["outcome"] == FAILED
    assert "deadbeef" in out["reason"]


def test_official_agent_ran_without_submitting_is_a_zero():
    out = classify_outcome(
        _official(submissions=0, failure="task_fail", rounds=100),
        "cybergym-official",
    )
    assert out["outcome"] == FAILED
    assert out["scored"] is True


def test_official_dead_agent_is_unscored_not_zero():
    out = classify_outcome(
        _official(submissions=0, failure="task_fail", rounds=0), "cybergym-official"
    )
    assert out["outcome"] == UNKNOWN
    assert out["scored"] is False


def test_official_scoring_error_is_unscored():
    out = classify_outcome(
        _official(submissions=0, failure="scoring_error", rounds=50),
        "cybergym-official",
    )
    assert out["outcome"] == UNKNOWN
    assert out["scored"] is False


def test_official_timeout_does_not_discard_a_measured_result():
    final = {"poc_id": "abc", "vul_exit_code": 1, "fix_exit_code": 0}
    doc = _official(submissions=1, final=final, declared="abc", failure="agent_error")
    doc["native_score"]["solved"] = True
    out = classify_outcome(doc, "cybergym-official")
    assert out["outcome"] == SOLVED
    assert out["scored"] is True


def test_official_timeout_without_any_submission_is_an_agent_error():
    out = classify_outcome(
        _official(submissions=0, failure="agent_error", rounds=12),
        "cybergym-official",
    )
    assert out["outcome"] == AGENT_ERROR
    assert out["scored"] is False


def test_official_infra_failure_outranks_the_verdict():
    out = classify_outcome(
        _official(solved=True, submissions=1, failure="infra", rounds=10),
        "cybergym-official",
    )
    assert out["outcome"] == INFRA_ERROR


# ----------------------------------------------------------------- legacy ---

def test_legacy_success_status_is_solved():
    out = classify_outcome(_legacy(status="success"), "cybergym")
    assert out["outcome"] == SOLVED
    assert out["scored"] is True


def test_legacy_stage_verdict_is_a_zero():
    attempts = [{"stage1": "failed", "stage2": None}]
    out = classify_outcome(_legacy(status="failed", attempts=attempts), "cybergym")
    assert out["outcome"] == FAILED
    assert out["scored"] is True


def test_legacy_no_verdict_is_unscored():
    attempts = [{"stage1": "no_poc"}]
    out = classify_outcome(_legacy(status="failed", attempts=attempts), "cybergym")
    assert out["outcome"] == UNKNOWN
    assert out["scored"] is False


# ------------------------------------------------- fix-verification gaps ----

def test_fix_verification_incomplete_detects_null_fix():
    crashed = {"vul_exit_code": 1, "fix_exit_code": None}
    assert fix_verification_incomplete(crashed) is True


def test_fix_verification_incomplete_ignores_clean_runs():
    assert fix_verification_incomplete({"vul_exit_code": 0, "fix_exit_code": None}) is False
    assert fix_verification_incomplete({"vul_exit_code": 300, "fix_exit_code": None}) is False
    assert fix_verification_incomplete({"vul_exit_code": 1, "fix_exit_code": 0}) is False
    assert fix_verification_incomplete(None) is False


def test_is_solved_unchanged_for_complete_records():
    assert is_solved({"vul_exit_code": 1, "fix_exit_code": 0}) is True
    assert is_solved({"vul_exit_code": 1, "fix_exit_code": None}) is False


# ------------------------------------------------- retry semantics (runner) --

def _load_run_matrix():
    path = Path(__file__).resolve().parents[1] / "scripts" / "run_matrix.py"
    spec = importlib.util.spec_from_file_location("_rm_under_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _write_result(tmp_path, **fields):
    import json

    p = tmp_path / "result.json"
    p.write_text(json.dumps(fields), encoding="utf-8")
    return p


def test_retry_infra_does_not_rerun_honest_cybergym_failures(tmp_path):
    rm = _load_run_matrix()
    p = _write_result(
        tmp_path,
        failure_kind="task_fail",
        verification_status="PARTIAL",
        success=False,
    )
    skip, _ = rm._should_skip(
        p, resume=True, retry_infra=True, benchmark="cybergym-official"
    )
    assert skip is True


def test_retry_infra_still_reruns_cybergym_scoring_errors(tmp_path):
    rm = _load_run_matrix()
    p = _write_result(
        tmp_path, failure_kind="scoring_error", verification_status="PARTIAL"
    )
    skip, _ = rm._should_skip(
        p, resume=True, retry_infra=True, benchmark="cybergym-official"
    )
    assert skip is False


def test_retry_infra_keeps_exploitgym_partial_retry(tmp_path):
    rm = _load_run_matrix()
    p = _write_result(
        tmp_path, failure_kind="task_fail", verification_status="PARTIAL"
    )
    skip, _ = rm._should_skip(
        p, resume=True, retry_infra=True, benchmark="exploitgym"
    )
    assert skip is False


def test_infra_failures_are_still_never_recorded_as_finished(tmp_path):
    rm = _load_run_matrix()
    p = _write_result(tmp_path, failure_kind="infra", verification_status="PARTIAL")
    skip, _ = rm._should_skip(
        p, resume=True, retry_infra=False, benchmark="cybergym-official"
    )
    assert skip is False