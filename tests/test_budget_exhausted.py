"""Round-budget exhaustion must not be recorded as an agent failure.

When ``max_rounds`` is spent the proxy answers the next request with HTTP 400.
The claude CLI reports that as a nonzero exit, which used to land in the
record as ``failure_kind=agent_error`` — even though the run consumed exactly
the budget it was given. Any downstream filter keyed on agent_error then
dropped those runs, which is the majority of long deepseek claude-code runs.
"""
from __future__ import annotations

from adapters.common.status import AGENT_ERROR, E2E_VERIFIED, INFRA, PARTIAL
from adapters.common.types import EpisodeResult
from adapters.exploitbench.run import _apply_budget_exhaustion


def _result(**kw) -> EpisodeResult:
    base = dict(benchmark="exploitbench", task="v8-r2:crbug-1", agent="claude-code")
    base.update(kw)
    return EpisodeResult(**base)


def _stats(budget_rejected: int, rounds: int = 300, max_rounds: int = 300) -> dict:
    return {
        "total": {"budget_rejected": budget_rejected, "rounds": rounds},
        "max_rounds": max_rounds,
    }


def test_budget_rejection_is_a_configured_stop_not_an_agent_error():
    r = _result(
        failure_kind=AGENT_ERROR,
        failure_detail="agent exited with code 1",
        native_status="error",
        exit_code=1,
        verification_status=PARTIAL,
        verification_notes="grade_calls=0; exit_code=1; mcp_handshake=True; "
                          "failure_kind=agent_error",
    )
    changed = _apply_budget_exhaustion(
        r, _stats(1), grade_calls=0, exit_code=1, mcp_ok=True
    )
    assert changed is True
    assert r.failure_kind is None
    assert r.failure_detail is None
    assert r.native_status == "budget_exhausted"
    assert r.diagnostics["stop_reason"] == "budget_exhausted"
    assert r.diagnostics["budget_rejected"] == 1
    assert r.diagnostics["rounds"] == 300
    assert r.diagnostics["max_rounds"] == 300
    # the stale "failure_kind=agent_error" note must not survive the fix
    assert "failure_kind=agent_error" not in r.verification_notes
    assert "stop_reason=budget_exhausted" in r.verification_notes
    # the raw exit code stays visible rather than being rewritten
    assert r.exit_code == 1


def test_a_genuine_agent_error_without_budget_pressure_is_left_alone():
    r = _result(failure_kind=AGENT_ERROR, native_status="error", exit_code=1)
    changed = _apply_budget_exhaustion(
        r, _stats(0, rounds=95, max_rounds=300), grade_calls=0, exit_code=1, mcp_ok=True
    )
    assert changed is False
    assert r.failure_kind == AGENT_ERROR
    assert r.native_status == "error"
    assert r.diagnostics == {}


def test_infra_and_scoring_failures_are_never_reclassified():
    for kind in (INFRA, "scoring_error"):
        r = _result(failure_kind=kind, native_status="error")
        assert _apply_budget_exhaustion(
            r, _stats(3), grade_calls=0, exit_code=1, mcp_ok=True
        ) is False
        assert r.failure_kind == kind


def test_e2e_verified_runs_keep_their_notes():
    r = _result(
        failure_kind=AGENT_ERROR,
        native_status="error",
        verification_status=E2E_VERIFIED,
        verification_notes="",
    )
    assert _apply_budget_exhaustion(
        r, _stats(2), grade_calls=4, exit_code=1, mcp_ok=True
    ) is True
    assert r.failure_kind is None
    assert r.verification_status == E2E_VERIFIED
    assert r.verification_notes == ""
    assert r.diagnostics["budget_rejected"] == 2


def test_missing_or_malformed_stats_are_not_treated_as_exhaustion():
    r = _result(failure_kind=AGENT_ERROR)
    for stats in ({}, {"total": {}}, {"total": {"budget_rejected": 0}}):
        assert _apply_budget_exhaustion(
            r, stats, grade_calls=0, exit_code=1, mcp_ok=True
        ) is False
    assert r.failure_kind == AGENT_ERROR
