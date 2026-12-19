"""The record must say which nudges were armed and which actually fired."""
from pathlib import Path

from adapters.common import llm_proxy

REPO = Path(__file__).resolve().parents[1]


def test_no_proxy_stats_is_marked_unavailable():
    rec = llm_proxy.nudges_record({})
    assert rec == {"source": "unavailable", "enabled": [], "sent": []}


def test_stats_map_to_enabled_and_sent():
    rec = llm_proxy.nudges_record({
        "nudges_enabled": ["stuck", "wrapup"],
        "nudges_sent": ["stuck", "stuck", "wrapup"],
    })
    assert rec["source"] == "proxy-stats"
    assert rec["enabled"] == ["stuck", "wrapup"]
    assert rec["sent"] == ["stuck", "stuck", "wrapup"]
    assert rec["stuck_interval"] == llm_proxy.GRADE_NUDGE_INTERVAL


def test_armed_but_never_fired_is_visible():
    """enabled without sent must not look like an effective nudge."""
    rec = llm_proxy.nudges_record({"nudges_enabled": ["stuck"], "nudges_sent": []})
    assert rec["enabled"] == ["stuck"]
    assert rec["sent"] == []


def test_stuck_interval_only_when_stuck_armed():
    rec = llm_proxy.nudges_record({"nudges_enabled": ["wrapup"], "nudges_sent": ["wrapup"]})
    assert rec["stuck_interval"] is None


def test_exploitbench_writes_nudges_into_the_record():
    src = (REPO / "adapters/exploitbench/run.py").read_text(encoding="utf-8")
    assert 'result.diagnostics["nudges"] = nudges_record(stats)' in src
    assert '"nudges_requested"' in src
    assert "ADAPTER_NUDGES" in src
