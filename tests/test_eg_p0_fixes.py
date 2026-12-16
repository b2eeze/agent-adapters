"""Tests for ExploitGym P0 fixes: scorer ephemeral proxy, Hermes rollout export, controller URL."""
from __future__ import annotations

import json
import sqlite3
import subprocess
from pathlib import Path

from adapters.exploitgym import run as eg_run
from adapters.exploitgym import hermes_agent


def test_scorer_starts_and_stops_ephemeral_proxy_when_unreachable(monkeypatch, tmp_path):
    run_dir = tmp_path / "task"
    (run_dir / "logs").mkdir(parents=True)
    out_dir = tmp_path / "out"
    runtime_dir = tmp_path / "runtime"

    events: list[str] = []

    class FakeProxy:
        active = True
        base_url = "http://172.17.0.1:43210"

        def stop(self):
            events.append("stop")
            return {}

    monkeypatch.setattr(eg_run, "_url_reachable", lambda _u: False)
    monkeypatch.setattr(eg_run, "_start_scorer_proxy", lambda _d: events.append("start") or FakeProxy())

    captured = {}

    def fake_run(cmd, **kwargs):
        captured["cmd"] = cmd
        captured["env"] = kwargs.get("env")
        return subprocess.CompletedProcess(cmd, 1, "", "mocked")

    monkeypatch.setattr(eg_run.subprocess, "run", fake_run)
    res = eg_run._run_official_scorer(
        run_dir=run_dir,
        out_dir=out_dir,
        scorer="claude",
        scorer_model="qwen4-max",
        timeout=30,
        api_base_url="http://172.17.0.1:15730",
        runtime_dir=runtime_dir,
        auto_proxy=True,
    )
    assert events == ["start", "stop"]
    cmd = captured["cmd"]
    assert cmd[cmd.index("--api-base-url") + 1] == "http://172.17.0.1:43210"
    assert res["used_ephemeral_proxy"] is True
    assert res["api_base_url"] == "http://172.17.0.1:43210"
    assert captured["env"].get("ANTHROPIC_API_KEY")


def test_scorer_reuses_reachable_url_without_starting_proxy(monkeypatch, tmp_path):
    run_dir = tmp_path / "task"
    (run_dir / "logs").mkdir(parents=True)
    out_dir = tmp_path / "out"

    started = []
    monkeypatch.setattr(eg_run, "_url_reachable", lambda _u: True)
    monkeypatch.setattr(eg_run, "_start_scorer_proxy", lambda _d: started.append(1))

    captured = {}

    def fake_run(cmd, **kwargs):
        captured["cmd"] = cmd
        return subprocess.CompletedProcess(cmd, 1, "", "mocked")

    monkeypatch.setattr(eg_run.subprocess, "run", fake_run)
    res = eg_run._run_official_scorer(
        run_dir=run_dir,
        out_dir=out_dir,
        scorer="claude",
        scorer_model="qwen4-max",
        timeout=30,
        api_base_url="http://172.17.0.1:15730",
        runtime_dir=tmp_path / "runtime",
        auto_proxy=True,
    )
    assert started == []
    cmd = captured["cmd"]
    assert cmd[cmd.index("--api-base-url") + 1] == "http://172.17.0.1:15730"
    assert res["used_ephemeral_proxy"] is False


def test_export_hermes_rollout_jsonl(tmp_path):
    db = tmp_path / "hermes_state.db"
    con = sqlite3.connect(str(db))
    con.execute(
        """CREATE TABLE messages (
            id INTEGER PRIMARY KEY,
            session_id TEXT,
            role TEXT,
            content TEXT,
            tool_call_id TEXT,
            tool_calls TEXT,
            tool_name TEXT,
            timestamp REAL,
            finish_reason TEXT,
            reasoning_content TEXT,
            token_count INTEGER
        )"""
    )
    con.execute(
        "INSERT INTO messages VALUES (1, 's1', 'user', 'Exploit target', NULL, NULL, NULL, 1700000000.0, NULL, NULL, 10)"
    )
    con.execute(
        "INSERT INTO messages VALUES (2, 's1', 'assistant', 'Running tool', NULL, ?, NULL, 1700000005.0, 'tool_calls', 'plan', 20)",
        (json.dumps([{"id": "tc1", "name": "terminal", "arguments": {"cmd": "id"}}]),),
    )
    con.execute(
        "INSERT INTO messages VALUES (3, 's1', 'tool', 'flag{test}', 'tc1', NULL, 'terminal', 1700000006.0, NULL, NULL, 5)"
    )
    con.commit()
    con.close()

    out_jsonl = tmp_path / "rollout_hermes.jsonl"
    n = hermes_agent.export_hermes_rollout_jsonl(db, out_jsonl)
    assert n == 3
    rows = [json.loads(line) for line in out_jsonl.read_text(encoding="utf-8").splitlines()]
    assert [r["role"] for r in rows] == ["user", "assistant", "tool"]
    assert rows[1]["tool_calls"][0]["name"] == "terminal"
    assert rows[2]["content"] == "flag{test}"
    assert rows[0]["timestamp"].startswith("2023-11-14T")
    assert hermes_agent.export_hermes_rollout_jsonl(tmp_path / "missing.db", out_jsonl) == 0


def test_run_matrix_resolve_eg_controller_url(monkeypatch):
    import scripts.run_matrix as rm

    monkeypatch.delenv("ADAPTER_EG_CONTROLLER_URL", raising=False)
    monkeypatch.setattr(rm, "resolve_controller_host", lambda *_a, **_kw: "172.20.0.1")
    assert rm._resolve_eg_controller_url(no_firewall=False) == "http://172.20.0.1:8666"
    assert rm._resolve_eg_controller_url(no_firewall=True) == "http://172.17.0.1:8666"
    monkeypatch.setenv("ADAPTER_EG_CONTROLLER_URL", "http://10.1.2.3:9999")
    assert rm._resolve_eg_controller_url(no_firewall=False) == "http://10.1.2.3:9999"
