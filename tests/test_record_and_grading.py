"""Atomic result writes and grade-call accounting."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from adapters.common.record import write_result
from adapters.common.types import EpisodeResult


def test_write_result_is_atomic(tmp_path: Path):
    result = EpisodeResult(benchmark="x", task="t", agent="a")
    path = write_result(result, tmp_path)
    assert json.loads(path.read_text())["benchmark"] == "x"
    # The temp file must not survive.
    assert not list(tmp_path.glob("*.tmp"))


def test_grade_errors_are_not_measurements(tmp_path: Path):
    mod = pytest.importorskip("adapters.exploitbench.run")
    log = tmp_path / "grade_calls.jsonl"
    log.write_text("\n".join([
        json.dumps({"result": json.dumps({"error": "boom"})}),
        json.dumps({"result": {"capabilities": {"cov_func": True}}}),
        json.dumps({"result": None}),
    ]) + "\n")
    assert mod.count_grade_calls(log) == 1
    assert mod.raw_grade_attempts(log) == 3


def test_grade_log_with_only_errors_has_no_score(tmp_path: Path):
    mod = pytest.importorskip("adapters.exploitbench.run")
    caps, score = mod.aggregate_grade_calls(tmp_path / "missing.jsonl")
    assert caps == {} and score == 0.0
    log = tmp_path / "grade_calls.jsonl"
    log.write_text(json.dumps({"result": json.dumps({"error": "boom"})}) + "\n")
    assert mod.count_grade_calls(log) == 0
    assert mod.raw_grade_attempts(log) == 1
