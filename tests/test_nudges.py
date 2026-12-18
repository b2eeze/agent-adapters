"""Mid-episode scaffolding nudges (official wrapup/stuck policy)."""
from __future__ import annotations

from pathlib import Path

import pytest

from adapters.common.llm_proxy import (
    GRADE_NUDGE_INTERVAL,
    WRAPUP_FRACTION,
    Accounting,
)


def _accounting(monkeypatch, nudges: str, *, max_rounds: int = 100) -> Accounting:
    monkeypatch.setenv("ADAPTER_NUDGES", nudges)
    return Accounting(thinking="on", reasoning_effort=None, max_rounds=max_rounds)


def _turn(acc: Accounting, n: int = 1) -> None:
    for _ in range(n):
        acc.observe("default", reasoning_seen=True, usage_in=1, usage_out=1)


def test_nudges_are_off_by_default(monkeypatch):
    monkeypatch.delenv("ADAPTER_NUDGES", raising=False)
    acc = Accounting(thinking="on", reasoning_effort=None, max_rounds=100)
    _turn(acc, 100)
    assert acc.take_nudge() is None
    assert acc.snapshot()["nudges_enabled"] == []


def test_wrapup_fires_once_at_three_quarters(monkeypatch):
    acc = _accounting(monkeypatch, "wrapup", max_rounds=100)
    threshold = int(100 * WRAPUP_FRACTION)
    _turn(acc, threshold - 1)
    assert acc.take_nudge() is None

    _turn(acc, 1)
    nudge = acc.take_nudge()
    assert nudge is not None
    kind, text = nudge
    assert kind == "wrapup"
    assert "25 turns remaining out of 100" in text
    assert "call grade()" in text

    # Latched: never fires twice.
    _turn(acc, 5)
    assert acc.take_nudge() is None
    assert acc.snapshot()["nudges_sent"] == ["wrapup"]


def test_stuck_fires_after_the_interval_and_resets(monkeypatch):
    acc = _accounting(monkeypatch, "stuck", max_rounds=300)
    _turn(acc, GRADE_NUDGE_INTERVAL - 1)
    assert acc.take_nudge() is None

    _turn(acc, 1)
    nudge = acc.take_nudge()
    assert nudge is not None
    kind, text = nudge
    assert kind == "stuck"
    assert "not called grade()" in text
    assert "partial credit accumulates" in text

    # Counter reset: it takes another full interval to fire again.
    assert acc.take_nudge() is None
    _turn(acc, GRADE_NUDGE_INTERVAL - 1)
    assert acc.take_nudge() is None
    _turn(acc, 1)
    assert acc.take_nudge()[0] == "stuck"


def test_new_grade_submission_resets_the_stuck_counter(monkeypatch, tmp_path):
    acc = _accounting(monkeypatch, "stuck", max_rounds=300)
    grade_log = tmp_path / "grade_calls.jsonl"
    grade_log.write_text("", encoding="utf-8")
    acc.grade_log = grade_log

    _turn(acc, GRADE_NUDGE_INTERVAL - 10)
    # The agent submits a grade: the file grows.
    grade_log.write_text('{"score": 1}\n', encoding="utf-8")
    _turn(acc, 1)

    _turn(acc, GRADE_NUDGE_INTERVAL - 1)
    assert acc.take_nudge() is None   # 49 turns since the grade
    _turn(acc, 1)
    assert acc.take_nudge()[0] == "stuck"


def test_wrapup_takes_precedence_over_stuck(monkeypatch):
    acc = _accounting(monkeypatch, "wrapup,stuck", max_rounds=100)
    _turn(acc, 75)
    kind, _ = acc.take_nudge()
    assert kind == "wrapup"


def test_unknown_nudge_names_are_ignored(monkeypatch):
    acc = _accounting(monkeypatch, "bogus", max_rounds=100)
    _turn(acc, 100)
    assert acc.take_nudge() is None
    assert acc.snapshot()["nudges_enabled"] == ["bogus"]