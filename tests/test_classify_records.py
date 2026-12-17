"""Offline outcome reporting for historical and current exports."""

import copy
import json
import sys

import pytest

from scripts import classify_records as report


def record():
    return {
        "benchmark": "exploitbench",
        "model": "m",
        "agent": "a",
        "rounds": {"total": 300, "max_rounds": 300, "budget_hit": True, "budget_rejected": 1},
        "status": {
            "failure_kind": "agent_error",
            "exit_code": 1,
            "failure_detail": "agent exited with code 1",
        },
        "native_score": {"score": 0.0, "grade_calls_count": 1},
        "outcome": {"outcome": "agent_error", "scored": True},
    }


def bucket(doc, recompute=False):
    return report._report_outcome(doc, recompute=recompute, legacy_flag_unknown=False)


@pytest.mark.parametrize("limit", [100, 300])
@pytest.mark.parametrize("score,calls,expected", [
    (0.0, 1, "failed"),
    (0.5, 1, "solved"),
    (0.0, 0, "unknown"),
])
def test_report_uses_grade_evidence_at_limit(limit, score, calls, expected):
    doc = record()
    doc["rounds"].update(total=limit, max_rounds=limit)
    if limit == 100:
        del doc["outcome"]
    doc["native_score"].update(score=score, grade_calls_count=calls)
    original = copy.deepcopy(doc)
    for recompute in (False, True):
        result = bucket(doc, recompute)
        assert result["outcome"] == expected
        assert result["scored"] is bool(calls)
    assert doc == original


@pytest.mark.parametrize("section,patch", [
    ("rounds", {"budget_rejected": 0}),
    ("rounds", {"budget_rejected": None}),
    ("rounds", {"total": 299}),
    ("rounds", {"budget_hit": False}),
    ("rounds", {"max_rounds": None}),
    ("status", {"exit_code": 137}),
    ("status", {"failure_detail": "other error"}),
])
def test_keep_errors_without_matching_evidence(section, patch):
    doc = record()
    doc[section].update(patch)
    assert bucket(doc)["outcome"] == "agent_error"
    assert bucket(doc, True)["outcome"] == "agent_error"


def test_independent_failures_and_other_benchmarks():
    doc = record()
    doc["benchmark"] = "other"
    assert bucket(doc)["outcome"] == "agent_error"
    doc = record()
    doc["outcome"]["outcome"] = "infra_error"
    assert bucket(doc)["outcome"] == "infra_error"
    doc.pop("outcome")
    doc["status"]["failure_kind"] = "infra"
    assert bucket(doc)["outcome"] == "infra_error"
    doc["interrupted"] = True
    assert bucket(doc)["outcome"] == "interrupted"


def test_json_report_preserves_source(tmp_path, monkeypatch, capsys):
    path = tmp_path / "record.json"
    raw = json.dumps(record())
    path.write_text(raw)
    monkeypatch.setattr(sys, "argv", ["report", "--store-dir", str(tmp_path), "--json"])
    report.main()
    assert json.loads(capsys.readouterr().out) == [
        {"benchmark": "exploitbench", "model": "m", "agent": "a", "outcome": "failed", "n": 1}
    ]
    assert path.read_text() == raw
