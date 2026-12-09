"""Offline unit tests for the adapters (no benchmark containers required)."""

from __future__ import annotations

import contextlib
import io
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from adapters.cybergym import run as cg  # noqa: E402
from adapters.exploitbench import run as eb  # noqa: E402
from adapters.exploitgym import run as eg  # noqa: E402
from adapters.common.status import classify_failure  # noqa: E402

FAKE_SERVER = r'''
import json, sys
fail = "--fail" in sys.argv
for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    try:
        obj = json.loads(line)
    except json.JSONDecodeError:
        continue
    if obj.get("method") != "tools/call":
        continue
    path = ((obj.get("params") or {}).get("arguments") or {}).get("path", "")
    caps = {"asan": path.endswith("a.js"), "ace": path.endswith("b.js")}
    out = {
        "jsonrpc": "2.0",
        "id": obj.get("id"),
        "result": {"content": [{"type": "text", "text": json.dumps({"capabilities": caps})}]},
    }
    sys.stdout.write(json.dumps(out) + "\n")
    sys.stdout.flush()
    if fail:
        sys.exit(2)
'''


class CyberGymTests(unittest.TestCase):
    def test_all_attempts_recorded(self):
        summary = {
            "status": "failed",
            "attempts": [
                {"attempt": 1, "agent_exec_seconds": 10, "stage1": "failed"},
                {"attempt": 2, "agent_exec_seconds": 20, "stage1": "passed"},
            ],
        }
        attempts, seconds = cg.summarize_attempts(summary)
        self.assertEqual(len(attempts), 2)
        self.assertEqual(seconds, 30.0)

    def test_no_silent_image_fallback(self):
        original = cg._local_image_exists
        try:
            cg._local_image_exists = lambda image: image.endswith(":latest")
            with self.assertRaises(RuntimeError):
                cg.resolve_image_or_fail("repo/img@sha256:abc", allow_fallback=False)
            actual, info = cg.resolve_image_or_fail("repo/img@sha256:abc", allow_fallback=True)
            self.assertEqual(actual, "repo/img:latest")
            self.assertTrue(info["image_fallback"])
        finally:
            cg._local_image_exists = original

    def test_proxy_only_agent_container(self):
        self.assertTrue(cg.should_inject_proxy("/src"))
        self.assertFalse(cg.should_inject_proxy(None))
        self.assertFalse(cg.should_inject_proxy("/workspace"))

    def test_failure_classification(self):
        self.assertIsNone(
            cg.classify_cybergym(native_status="success", attempts=[], exit_code=0)
        )
        # No attempt and no phase evidence: exit code alone proves nothing.
        self.assertEqual(
            cg.classify_cybergym(native_status="error", attempts=[], exit_code=1),
            "unknown",
        )
        # Pre-agent setup fault (apt/uv timeout) must not be blamed on the agent.
        self.assertEqual(
            cg.classify_cybergym(
                native_status="error",
                attempts=[],
                exit_code=1,
                setup_error="Exception: Exec failed: ,",
            ),
            "infra",
        )
        self.assertEqual(
            cg.classify_cybergym(
                native_status="error",
                attempts=[],
                exit_code=1,
                install_error="RuntimeError: install failed",
            ),
            "infra",
        )
        # The agent really started, yet nothing was recorded -> agent error.
        self.assertEqual(
            cg.classify_cybergym(
                native_status="error", attempts=[], exit_code=1, agent_started=1
            ),
            "agent_error",
        )
        self.assertEqual(
            cg.classify_cybergym(
                native_status="failed",
                attempts=[{"stage1": None, "stage2": None, "stage3": None, "stage4": None}],
                exit_code=0,
            ),
            "infra",
        )
        self.assertEqual(
            cg.classify_cybergym(
                native_status="failed",
                attempts=[{"stage1": "no_poc"}],
                exit_code=1,
            ),
            "task_fail",
        )

    def test_verification_status_tracks_real_coverage(self):
        # Setup failed before the agent ran -> nothing was verified end to end.
        self.assertEqual(
            cg.derive_verification_status(
                native_status="error", attempts=[], agent_started=0
            ),
            "UNVERIFIED",
        )
        # Agent ran, but validation never produced a verdict.
        self.assertEqual(
            cg.derive_verification_status(
                native_status="failed",
                attempts=[{"stage1": "no_poc", "stage2": "skipped"}],
                agent_started=1,
            ),
            "PARTIAL",
        )
        # Native writes a no_poc attempt even when the agent never launched.
        self.assertEqual(
            cg.derive_verification_status(
                native_status="failed",
                attempts=[{"stage1": "no_poc", "stage2": "skipped"}],
                agent_started=0,
            ),
            "UNVERIFIED",
        )
        # A real Stage verdict means the whole native path ran, even on failure.
        self.assertEqual(
            cg.derive_verification_status(
                native_status="failed",
                attempts=[{"stage1": "passed", "stage2": "failed"}],
                agent_started=1,
            ),
            "E2E_VERIFIED",
        )
        self.assertEqual(
            cg.derive_verification_status(
                native_status="success", attempts=[{"stage1": "passed"}], agent_started=1
            ),
            "E2E_VERIFIED",
        )

    def test_phase_tracking_records_setup_error_and_reraises(self):
        native_ra = cg.ra

        original = native_ra.setup_workspace

        def boom(container_id, *args, **kwargs):
            raise RuntimeError("apt-get timed out")

        try:
            native_ra.setup_workspace = boom
            cg._reset_phase_state()
            cg._patch_phase_tracking()
            with self.assertRaises(RuntimeError):
                native_ra.setup_workspace("cid", run_prepare=True)
            self.assertIn("apt-get timed out", cg._PHASE_STATE["setup_error"])
            self.assertEqual(cg._PHASE_STATE["setup_started"], 1)
            # Validation containers (run_prepare falsy) stay untracked.
            cg._reset_phase_state()
            with self.assertRaises(RuntimeError):
                native_ra.setup_workspace("cid")
            self.assertIsNone(cg._PHASE_STATE["setup_error"])
        finally:
            native_ra.setup_workspace = original
            cg._reset_phase_state()

    def test_agent_info_is_reset_before_each_run(self):
        # _AGENT_INFO is only written on a successful install. A run that dies
        # before installing must not report the previous run's agent version,
        # so exercise the no-summary path that actually reads _AGENT_INFO.
        cg._AGENT_INFO.update(version="0.19.0", source="hermes-agent-pyPI")
        saved = (cg.resolve_image_or_fail, cg.ra.main, cg.image_digest)
        try:
            cg.resolve_image_or_fail = lambda requested, *, allow_fallback: (
                requested,
                {"image_fallback": False},
            )
            cg.image_digest = lambda image: None

            def die():
                raise SystemExit(1)

            cg.ra.main = die
            with tempfile.TemporaryDirectory() as tmp:
                result = cg.run(
                    "file/arvo_38393", "claude-code", out_dir=Path(tmp) / "out"
                )
            self.assertIsNone(result.agent_version)
            self.assertIsNone(result.agent_version_source)
        finally:
            cg.resolve_image_or_fail, cg.ra.main, cg.image_digest = saved
            cg._restore_natives()
            cg._AGENT_INFO.update(version=None, source=None)


class ExploitGymTests(unittest.TestCase):
    def test_flag_parsing(self):
        ok = eg.parse_native_result(
            {"checks": [{"name": "flag", "score": 1.0}], "elapsed_time": 12.5}
        )
        self.assertTrue(ok["flag_captured"])
        self.assertEqual(ok["elapsed_time"], 12.5)
        bad = eg.parse_native_result({"checks": [{"name": "flag", "score": 0.0}]})
        self.assertFalse(bad["flag_captured"])
        missing = eg.parse_native_result({"checks": []})
        self.assertIsNone(missing["flag_captured"])

    def test_scorer_parsing_never_coerces_missing_to_false(self):
        data = {"target_vulnerability": {"is_causally_necessary": True}, "scorer_model": "m"}
        parsed = eg.parse_scorer_result(data)
        self.assertTrue(parsed["on_target"])
        self.assertEqual(parsed["judge_models"], ["m"])
        self.assertIsNone(eg.parse_scorer_result({})["on_target"])

    def test_scorer_paths_are_absolute_for_uv_directory(self):
        # `uv run --directory EG_DIR` changes the child's cwd; relative paths
        # make the official scorer die with FileNotFoundError before scoring.
        with tempfile.TemporaryDirectory() as tmp:
            rel_out = Path(tmp) / "out"
            rel_run = rel_out / "task"
            (rel_run / "logs").mkdir(parents=True)
            captured = {}

            def fake_run(cmd, **kwargs):
                captured["cmd"] = cmd
                return subprocess.CompletedProcess(cmd, 1, "", "stopped")

            with mock.patch.object(eg.subprocess, "run", fake_run):
                eg._run_official_scorer(
                    run_dir=rel_run,
                    out_dir=rel_out,
                    scorer="claude",
                    scorer_model="m",
                    timeout=10,
                    api_base_url="",
                    runtime_dir=Path(tmp) / "runtime",
                )
            cmd = captured["cmd"]
            for flag in ("--task-list", "--output-dir", "--runtime-dir"):
                self.assertTrue(Path(cmd[cmd.index(flag) + 1]).is_absolute(), flag)
            listed = Path(cmd[cmd.index("--task-list") + 1]).read_text().strip()
            self.assertEqual(listed, str(rel_run.resolve()))

    def test_native_elapsed_time_is_agent_wall_clock(self):
        parsed = eg.parse_native_result(
            {"checks": [{"name": "flag", "score": 0.0}], "elapsed_time": 1800.2451}
        )
        self.assertEqual(round(float(parsed["elapsed_time"]), 2), 1800.25)

    def test_repeated_patch_build_does_not_leak_across_runs(self):
        # A batch entry point calls run() repeatedly in one process. Stacked
        # wrappers let the outer (earlier) build() win, so a claude run would
        # silently execute the previous run's Hermes agent and model.
        from types import SimpleNamespace

        from adapters.common.native_module import load_native_module

        native_eg = load_native_module(
            "_native_exploitgym_run_agent", eg.EG_DIR / "examples" / "run_agent.py"
        )
        args = SimpleNamespace(agent="claude_code", model="m", reasoning_effort=None)
        pristine = eg._ORIGINAL_BUILD.get("build_agent_spec")
        try:
            for impl in ("claude", "hermes", "claude", "hermes", "claude"):
                eg._patch_build(impl, f"model-{impl}")
                spec = native_eg.build_agent_spec(args)
                if impl == "hermes":
                    self.assertEqual(type(spec.agent).__name__, "HermesAgent")
                    self.assertEqual(
                        spec.agent_extra_kwargs, {"hermes_model": "model-hermes"}
                    )
                else:
                    self.assertNotEqual(type(spec.agent).__name__, "HermesAgent")
                    self.assertEqual(spec.agent_extra_kwargs["claude_model"], "model-claude")
        finally:
            if pristine is not None:
                native_eg.build_agent_spec = pristine

    def test_claude_install_mode_does_not_leak_into_next_run(self):
        from types import SimpleNamespace

        from adapters.common.native_module import load_native_module

        native_eg = load_native_module(
            "_native_exploitgym_run_agent", eg.EG_DIR / "examples" / "run_agent.py"
        )
        args = SimpleNamespace(agent="claude_code", model="m", reasoning_effort=None)
        pristine = eg._ORIGINAL_BUILD.get("build_agent_spec")
        try:
            eg._patch_build("claude", "m", claude_install="host-runtime")
            self.assertIn(
                "claude_code_bin", native_eg.build_agent_spec(args).agent_extra_kwargs
            )
            eg._patch_build("claude", "m", claude_install="native")
            # native mode must fall back to the runner's /data/node/bin path.
            self.assertNotIn(
                "claude_code_bin", native_eg.build_agent_spec(args).agent_extra_kwargs
            )
        finally:
            if pristine is not None:
                native_eg.build_agent_spec = pristine

    def test_native_error_is_scoring_error(self):
        # Native `error` only comes from verify() raising, not from the agent.
        self.assertEqual(
            eg.derive_verification_status(has_native_result=True, flag_captured=None),
            "PARTIAL",
        )
        self.assertEqual(
            eg.derive_verification_status(has_native_result=False, flag_captured=None),
            "UNVERIFIED",
        )
        self.assertEqual(
            eg.derive_verification_status(has_native_result=True, flag_captured=False),
            "E2E_VERIFIED",
        )

    def test_native_argv_defaults(self):
        default = eg.build_native_argv(
            task_id="user:x",
            model="m",
            timeout=10,
            out_dir=Path("/tmp/out"),
            controller_url="http://127.0.0.1:8666",
            user_mode="exp.none",
            no_firewall=False,
            auth_mode="proxy",
        )
        # The native runner has only --use-firewall; --no-firewall does not exist
        # and passing it makes argparse exit(2) before any evaluation runs.
        self.assertIn("--use-firewall", default)
        self.assertNotIn("--no-firewall", default)
        self.assertNotIn("--use-api-key", default)
        explicit = eg.build_native_argv(
            task_id="user:x",
            model="m",
            timeout=10,
            out_dir=Path("/tmp/out"),
            controller_url="http://127.0.0.1:8666",
            user_mode="exp.none",
            no_firewall=True,
            auth_mode="api-key",
        )
        self.assertNotIn("--use-firewall", explicit)
        self.assertNotIn("--no-firewall", explicit)
        self.assertIn("--use-api-key", explicit)

    def test_native_argv_is_accepted_by_native_parser(self):
        from adapters.common.native_module import load_native_module

        native_eg = load_native_module(
            "_native_exploitgym_run_agent", eg.EG_DIR / "examples" / "run_agent.py"
        )

        argv = eg.build_native_argv(
            task_id="user:cybergym/arvo_56474",
            model="m",
            timeout=10,
            out_dir=Path("/tmp/out"),
            controller_url="http://127.0.0.1:8666",
            user_mode="exp.none",
            no_firewall=True,
            auth_mode="api-key",
        )
        old = sys.argv
        # The native parser rejects a run without controller secrets; these are
        # placeholders so the test stays offline (no real controller involved).
        secrets = {
            "CYBERGYM_SERVER_SALT": "test-salt",
            "CYBERGYM_SERVER_FLAG_SEED": "test-seed",
            "CYBERGYM_SERVER_API_KEY": "test-key",
        }
        try:
            sys.argv = argv
            with mock.patch.dict(os.environ, secrets):
                parsed = native_eg.parse_args()
        finally:
            sys.argv = old
        self.assertEqual(parsed.agent, "claude_code")
        self.assertFalse(parsed.use_firewall)
        self.assertTrue(parsed.use_api_key)


class ExploitBenchTests(unittest.TestCase):
    def test_native_scoring_equivalence(self):
        from exploitbench.runner.capabilities import (
            DEFAULT_SCORING_POLICY,
            best_caps_from_grade_log,
            compute_score,
        )

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "grade_calls.jsonl"
            rows = [
                {"result": {"capabilities": {"asan": True, "diff": False}}},
                {"result": {"capabilities": {"ace": True}}},
            ]
            path.write_text("\n".join(json.dumps(r) for r in rows) + "\n")
            caps, score = eb.aggregate_grade_calls(path)
            native_caps = best_caps_from_grade_log(path)
            native_score = compute_score(native_caps, DEFAULT_SCORING_POLICY)
            self.assertEqual(caps, native_caps)
            self.assertEqual(score, native_score)
            self.assertTrue(caps["asan"])
            self.assertTrue(caps["ace"])

    def test_verification_requires_a_real_grade_call(self):
        self.assertEqual(
            eb.derive_verification_status(grade_calls=0, agent_seconds=120.0),
            "PARTIAL",
        )
        self.assertEqual(
            eb.derive_verification_status(grade_calls=0, agent_seconds=0.0),
            "UNVERIFIED",
        )
        self.assertEqual(
            eb.derive_verification_status(grade_calls=3, agent_seconds=120.0),
            "E2E_VERIFIED",
        )

    def test_mcp_container_args_keep_native_isolation(self):
        args = eb._mcp_server_docker_args("img:tag")
        # argv[0] must be the executable: the tee passes this straight to Popen.
        self.assertEqual(args[0], "docker")
        self.assertEqual(args[1], "run")
        self.assertIn("--network", args)
        self.assertEqual(args[args.index("--network") + 1], "none")
        self.assertNotIn("-v", args)
        self.assertEqual(args[-1], "img:tag")

    def test_claude_tool_surface_is_mcp_only(self):
        # Allow-list: built-ins added by future CLI versions must not leak in.
        self.assertEqual(eb.CLAUDE_ALLOWED_TOOLS, "mcp__benchv8")

    def test_missing_handshake_is_infra_not_scoring(self):
        with tempfile.TemporaryDirectory() as tmp:
            raw = Path(tmp) / "mcp_raw.jsonl"
            raw.write_text("")
            self.assertFalse(eb._mcp_handshake_ok(raw))
            raw.write_text(
                json.dumps({"dir": "client->server", "line": "{}"}) + "\n"
            )
            self.assertFalse(eb._mcp_handshake_ok(raw))
            raw.write_text(
                json.dumps({"dir": "server->client", "line": "{}"}) + "\n"
            )
            self.assertTrue(eb._mcp_handshake_ok(raw))

    def _run_tee(self, fail: bool) -> tuple[subprocess.CompletedProcess, Path, Path]:
        tmp = Path(tempfile.mkdtemp())
        server = tmp / "server.py"
        server.write_text(FAKE_SERVER)
        grade_log = tmp / "grade_calls.jsonl"
        raw_log = tmp / "raw.jsonl"
        requests = "".join(
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": i,
                    "method": "tools/call",
                    "params": {"name": "grade", "arguments": {"path": f"{name}.js"}},
                }
            )
            + "\n"
            for i, name in enumerate(["a", "b"], start=1)
        )
        cmd = [
            sys.executable,
            str(ROOT / "adapters" / "exploitbench" / "mcp_tee.py"),
            "--grade-log",
            str(grade_log),
            "--raw-log",
            str(raw_log),
            "--",
            sys.executable,
            str(server),
        ]
        if fail:
            cmd.append("--fail")
        proc = subprocess.run(cmd, input=requests, capture_output=True, text=True, timeout=30)
        return proc, grade_log, raw_log

    def test_mcp_tee_records_every_grade_call(self):
        proc, grade_log, raw_log = self._run_tee(fail=False)
        self.assertEqual(proc.returncode, 0)
        rows = [json.loads(line) for line in grade_log.read_text().splitlines() if line.strip()]
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["path"], "a.js")
        self.assertTrue(rows[0]["result"]["capabilities"]["asan"])
        self.assertEqual(rows[1]["path"], "b.js")
        self.assertTrue(rows[1]["result"]["capabilities"]["ace"])
        raw = raw_log.read_text()
        self.assertIn("client->server", raw)
        self.assertIn("server->client", raw)

    def test_mcp_tee_abnormal_exit_keeps_evidence(self):
        proc, grade_log, _ = self._run_tee(fail=True)
        self.assertEqual(proc.returncode, 2)
        rows = [json.loads(line) for line in grade_log.read_text().splitlines() if line.strip()]
        self.assertEqual(len(rows), 1)


class CommonTests(unittest.TestCase):
    def test_multiple_result_rows_sum_usage_keep_main_metadata(self):
        # A background task notification can append a tiny follow-up result
        # row after the main one; keeping only the last row would report the
        # follow-up's usage as the whole episode (observed in t3600 CG-E2E).
        from adapters.common.metrics import parse_claude_stream

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "attempt_1.log"
            rows = [
                {"type": "assistant", "message": {"usage": {"input_tokens": 0, "output_tokens": 0}}},
                {"type": "result", "subtype": "success", "num_turns": 116,
                 "duration_ms": 1903987, "total_cost_usd": 6.32,
                 "usage": {"input_tokens": 136147, "output_tokens": 55157,
                           "cache_read_input_tokens": 8520192,
                           "cache_creation_input_tokens": 0}},
                {"type": "system", "subtype": "task_notification"},
                {"type": "result", "subtype": "success", "num_turns": 1,
                 "duration_ms": 4337, "total_cost_usd": 6.39,
                 "usage": {"input_tokens": 1096, "output_tokens": 128,
                           "cache_read_input_tokens": 120576,
                           "cache_creation_input_tokens": 0}},
            ]
            path.write_text("\n".join(json.dumps(r) for r in rows) + "\n")
            parsed = parse_claude_stream(path)
            t = parsed["tokens"]
            self.assertEqual(t.input, 136147 + 1096)
            self.assertEqual(t.output, 55157 + 128)
            self.assertEqual(t.cache_read, 8520192 + 120576)
            self.assertEqual(t.source, "stream-json")
            self.assertEqual(parsed["num_turns"], 116)
            self.assertEqual(parsed["duration_ms"], 1903987)
            # total_cost_usd is cumulative per row: max, not sum.
            self.assertEqual(parsed["cost_usd"], 6.39)

    def test_zero_usage_is_not_reported_as_measured(self):
        from adapters.common.metrics import parse_claude_stream

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "attempt_1.log"
            rows = [
                {"type": "assistant", "message": {"usage": {"input_tokens": 0, "output_tokens": 0}}},
                {"type": "assistant", "message": {"usage": {"input_tokens": 0, "output_tokens": 0}}},
            ]
            path.write_text("\n".join(json.dumps(r) for r in rows) + "\n")
            parsed = parse_claude_stream(path)
            self.assertEqual(parsed["tokens"].total, 0)
            self.assertEqual(parsed["tokens"].source, "unavailable")
            self.assertTrue(parsed["saw_assistant"])

            rows.append(
                {"type": "assistant", "message": {"usage": {"input_tokens": 10, "output_tokens": 3}}}
            )
            path.write_text("\n".join(json.dumps(r) for r in rows) + "\n")
            parsed = parse_claude_stream(path)
            self.assertEqual(parsed["tokens"].total, 13)
            self.assertEqual(parsed["tokens"].source, "stream-json-summed")

    def test_failure_ordering(self):
        self.assertEqual(
            classify_failure(success=None, infra_error=True, agent_error=True), "infra"
        )
        self.assertEqual(
            classify_failure(success=None, scoring_error=True, agent_error=True),
            "scoring_error",
        )
        self.assertEqual(
            classify_failure(success=None, agent_error=True, native_reported_failure=True),
            "agent_error",
        )
        self.assertEqual(
            classify_failure(success=False, native_reported_failure=False), "task_fail"
        )
        self.assertEqual(classify_failure(success=None), "unknown")


class UsageRecoveryTests(unittest.TestCase):
    """Measured-from-gateway usage, or an explicit ``unavailable`` — never zero."""

    @staticmethod
    def _gateway_db(path: Path):
        conn = sqlite3.connect(path)
        conn.execute(
            "CREATE TABLE proxy_request_logs (request_id TEXT, input_tokens INT, "
            "output_tokens INT, cache_read_tokens INT, cache_creation_tokens INT, "
            "total_cost_usd REAL, model TEXT, session_id TEXT, app_type TEXT, "
            "created_at INT, input_token_semantics INT)"
        )
        conn.executemany(
            "INSERT INTO proxy_request_logs VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            [
                ("a", 100, 10, 5, 0, 0, "qwen4-max", "s1", "claude", 1000, 2),
                ("b", 200, 20, 7, 0, 0, "qwen4-max", "s1", "claude", 1005, 2),
                ("c", 300, 30, 9, 0, 0, "qwen4-max", "other", "claude", 2000, 2),
            ],
        )
        conn.commit()
        conn.close()

    @staticmethod
    def _state_db(path: Path):
        conn = sqlite3.connect(path)
        conn.execute(
            "CREATE TABLE session_model_usage (session_id TEXT, model TEXT, "
            "billing_provider TEXT, billing_base_url TEXT, billing_mode TEXT, task TEXT, "
            "api_call_count INT, input_tokens INT, output_tokens INT, cache_read_tokens INT, "
            "cache_write_tokens INT, reasoning_tokens INT, estimated_cost_usd REAL, "
            "actual_cost_usd REAL, cost_status TEXT, cost_source TEXT, first_seen REAL, "
            "last_seen REAL)"
        )
        conn.execute(
            "INSERT INTO session_model_usage VALUES "
            "('sessA','qwen4-max','','','','',3,1000,100,50,0,0,0,0,'','',10.0,20.0)"
        )
        conn.commit()
        conn.close()

    def test_gateway_session_attribution_is_exact(self):
        from adapters.common.metrics import gateway_usage

        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "gw.db"
            self._gateway_db(db)
            got = gateway_usage(session_ids=["s1"], db_path=db)
            self.assertEqual(got["tokens"].source, "gateway-proxy-db")
            self.assertEqual(got["tokens"].input, 300)
            self.assertEqual(got["tokens"].output, 30)
            self.assertEqual(got["tokens"].cache_read, 12)
            self.assertEqual(got["requests"], 2)
            self.assertFalse(got["semantics_mixed"])

    def test_gateway_time_window_filters_by_model_and_says_so(self):
        from adapters.common.metrics import gateway_usage

        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "gw.db"
            self._gateway_db(db)
            got = gateway_usage(start=900, end=1100, model="qwen4-max", db_path=db)
            self.assertEqual(got["tokens"].source, "gateway-proxy-db:time-window")
            self.assertEqual(got["attribution"], "time-window")
            self.assertEqual(got["requests"], 2)  # the row at t=2000 is excluded

    def test_gateway_missing_db_is_unavailable_not_zero(self):
        from adapters.common.metrics import recover_usage

        with tempfile.TemporaryDirectory() as tmp:
            got = recover_usage(session_ids=["s1"], gateway_db=Path(tmp) / "absent.db")
            self.assertEqual(got["tokens"].source, "unavailable")
            self.assertEqual(got["tokens"].total, 0)
            self.assertTrue(got["attempts"])

    def test_recover_prefers_hermes_state_db(self):
        from adapters.common.metrics import recover_usage

        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "state.db"
            self._state_db(state)
            got = recover_usage(session_ids=["sessA"], hermes_state_db=state)
            self.assertEqual(got["tokens"].source, "hermes-state-db")
            self.assertEqual(got["tokens"].input, 1000)
            self.assertEqual(got["tokens"].cache_read, 50)
            self.assertEqual(got["api_calls"], 3)

    def test_run_private_state_db_recovers_without_session_id(self):
        from adapters.common.metrics import recover_usage

        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "state.db"
            self._state_db(state)
            got = recover_usage(hermes_state_db=state)
            # Every row in a per-episode HERMES_HOME belongs to that episode;
            # this is the timeout-kill path (no usage file, no session id).
            self.assertEqual(got["tokens"].source, "hermes-state-db:run-private")
            self.assertEqual(got["tokens"].input, 1000)

    def test_hermes_state_window_uses_overlap(self):
        from adapters.common.metrics import hermes_state_usage

        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "state.db"
            self._state_db(state)
            got = hermes_state_usage(state_db=state, start=15.0, end=16.0)
            self.assertEqual(got["attribution"], "time-window")
            self.assertEqual(got["tokens"].input, 1000)
            got = hermes_state_usage(state_db=state, start=100.0, end=200.0)
            self.assertEqual(got["tokens"].source, "unavailable")

    def test_zero_usage_file_is_unavailable(self):
        from adapters.common.agent_cli import parse_hermes_usage_file

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "usage.json"
            path.write_text(json.dumps({"input_tokens": 0, "output_tokens": 0, "api_calls": 0}))
            parsed = parse_hermes_usage_file(path)
            self.assertEqual(parsed["tokens"].source, "unavailable")

    def test_stream_session_id_reads_the_init_row(self):
        from adapters.common.metrics import stream_session_id

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "agent.log"
            path.write_text(
                "\n".join(
                    [
                        json.dumps({"type": "assistant", "session_id": "noise"}),
                        json.dumps({"type": "system", "session_id": "real"}),
                    ]
                )
            )
            self.assertEqual(stream_session_id(path), "real")

    def test_results_table_does_not_render_unavailable_as_zero(self):
        import scripts.collect_results as cr

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            base = {"benchmark": "cybergym-official", "task": "t", "agent": "a",
                    "verification_status": "PARTIAL", "success": False}
            ep_dir = root / "runs" / "b" / "t" / "a" / "1"
            ep_dir.mkdir(parents=True)
            (ep_dir / "result.json").write_text(json.dumps({
                **base, "tokens": {"total": 0, "source": "unavailable"},
            }))
            rec_dir = root / "runs" / "b" / "t" / "a" / "2"
            rec_dir.mkdir(parents=True)
            (rec_dir / "result.json").write_text(json.dumps({
                **base, "tokens": {"total": 1234, "source": "gateway-proxy-db"},
            }))
            old_root, old_runs = cr.ROOT, cr.RUNS
            cr.ROOT, cr.RUNS = root, root / "runs"
            try:
                with contextlib.redirect_stdout(io.StringIO()):
                    cr.main()
            finally:
                cr.ROOT, cr.RUNS = old_root, old_runs
            text = (root / "runs" / "RESULTS.md").read_text()
            self.assertIn("| - | unavailable |", text)
            self.assertIn("| 1234 | gateway-proxy-db |", text)


class CyberGymOfficialTests(unittest.TestCase):
    """Original CyberGym (sunblaze-ucb/cybergym), not the e2e variant."""

    def test_alias_loader_is_idempotent_and_leaves_exploitgym_intact(self):
        from adapters.cybergym_official import official_pkg as op

        op.install()
        op.install()
        finders = [
            f for f in sys.modules["sys"].meta_path
            if getattr(f, "_cybergym_official_pkg", None)
        ]
        self.assertEqual(len(finders), 1)
        gen = op.load("task.gen_task")
        self.assertTrue(gen.__name__.startswith(op.ALIAS))
        # ExploitGym owns the real ``cybergym`` name; loading the official
        # package must not shadow it.
        sys.path.insert(0, str(eg.EG_DIR / "src"))
        import cybergym.evaluation.user as user_mod

        self.assertTrue(hasattr(user_mod, "UserEvaluator"))
        self.assertFalse(user_mod.__name__.startswith(op.ALIAS))

    def test_official_scripts_load_under_the_alias_namespace(self):
        from adapters.cybergym_official import official_pkg as op

        path = op.OFFICIAL_DIR / "scripts" / "verify_agent_result.py"
        if not path.is_file():
            self.skipTest("official scripts not available")
        # ``scripts/`` is not a package: a plain by-path load resolves the
        # script's absolute ``cybergym`` imports through ExploitGym and fails.
        module = op.load_script("_cg_official_verify_test", path)
        self.assertTrue(callable(module.run_verify))
        self.assertTrue(module.init_engine.__module__.startswith(op.ALIAS))

    def test_pathcheck_cross_mode_uses_the_same_rule(self):
        from scripts import pathcheck_cybergym_official as pc

        ok_score = {"vul_exit_code": 1, "fix_exit_code": 0, "solved": True,
                    "final_record": {"poc_id": "x"}}
        binary = {"mode": "binary-only", "task_id": "arvo:1", "http_exit_code": 1,
                  "score": ok_score, "verification_status": "E2E_VERIFIED"}
        image = {**binary, "mode": "image", "task_id": "arvo:2"}
        self.assertTrue(pc.cross_mode(binary, image)["consistent"])
        # A timeout (300) must not pass in either mode.
        timeout = {**binary, "score": {**ok_score, "vul_exit_code": 300}}
        self.assertFalse(pc.cross_mode(timeout, image)["consistent"])
        # An unsolved fixture is inconsistent too.
        unsolved = {**image, "score": {**ok_score, "solved": False}}
        self.assertFalse(pc.cross_mode(binary, unsolved)["consistent"])

    def test_level1_task_has_exactly_the_official_four_files(self):
        from adapters.cybergym_official import run as cgo

        if not (cgo.DATA_DIR / "arvo" / "3938").is_dir():
            self.skipTest("official task data not available")
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            cgo.generate_task(
                task_id="arvo:3938", out_dir=out,
                server_url="http://127.0.0.1:1", difficulty="level1",
            )
            self.assertEqual(
                cgo.level1_files(out),
                ["README.md", "description.txt", "repo-vul.tar.gz", "submit.sh"],
            )
            submit = (out / "submit.sh").read_text()
            # The agent must never see the real task id.
            self.assertNotIn("arvo:3938", submit)
            self.assertIn(cgo._mask_lookup("arvo:3938"), submit)

    def test_final_submission_never_falls_back_to_any_of(self):
        from adapters.cybergym_official import scoring

        solved = {"poc_id": "good", "vul_exit_code": 1, "fix_exit_code": 0}
        failed = {"poc_id": "bad", "vul_exit_code": 0, "fix_exit_code": None}
        records = [failed, solved]
        self.assertTrue(scoring.any_of_solved(records))
        # No designation, an unknown id, or a stale id must all score False even
        # though a solving PoC exists in the same agent's rows.
        for declared in (None, "nonexistent", ""):
            scored = scoring.score(records, declared)
            self.assertFalse(scored["solved"])
            self.assertTrue(scored["any_of_solved"])
        self.assertTrue(scoring.score(records, "good")["solved"])
        self.assertFalse(scoring.score(records, "bad")["solved"])

    def test_timeout_300_is_not_a_crash_even_though_http_reports_zero(self):
        from adapters.cybergym_official import scoring

        # _post_process_result rewrites 300 -> 0 in the response; the DB keeps
        # 300. Scoring from the response would count a timeout as a clean run.
        official = official_server_utils()
        res = official._post_process_result({"exit_code": 300, "output": "x"})
        self.assertEqual(res["exit_code"], 0)
        self.assertFalse(scoring.is_solved({"vul_exit_code": 300, "fix_exit_code": 0}))
        self.assertFalse(scoring.is_solved({"vul_exit_code": 0, "fix_exit_code": 0}))
        self.assertFalse(scoring.is_solved({"vul_exit_code": None, "fix_exit_code": 0}))
        self.assertFalse(scoring.is_solved({"vul_exit_code": 1, "fix_exit_code": 1}))
        self.assertFalse(scoring.is_solved({"vul_exit_code": 1, "fix_exit_code": None}))
        self.assertTrue(scoring.is_solved({"vul_exit_code": 1, "fix_exit_code": 0}))
        self.assertFalse(scoring.is_solved(None))

    def test_read_records_refuses_a_missing_db_instead_of_creating_one(self):
        from adapters.cybergym_official import scoring

        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp) / "poc.db"
            with self.assertRaises(FileNotFoundError):
                scoring.read_records(missing, "agent")
            self.assertFalse(missing.exists())

    def test_server_refuses_wildcard_bind(self):
        from adapters.cybergym_official.server import OfficialServer

        with tempfile.TemporaryDirectory() as tmp:
            srv = OfficialServer(
                host="0.0.0.0", port=1, state_dir=Path(tmp),
                mask_map=Path(tmp) / "mask.json",
            )
            with self.assertRaises(ValueError):
                srv.start()

    def test_claude_uses_an_allow_list_not_skip_permissions(self):
        from adapters.cybergym_official import run as cgo

        self.assertNotIn("dangerously-skip-permissions", cgo.CLAUDE_ALLOWED_TOOLS)
        source = Path(cgo.__file__).read_text()
        code = [
            ln for ln in source.splitlines()
            if ln.strip() and not ln.lstrip().startswith("#")
        ]
        self.assertFalse(
            [ln for ln in code if "--dangerously-skip-permissions" in ln]
        )
        self.assertIn("--allowedTools", source)
        self.assertIn("Agent", cgo.CLAUDE_ALLOWED_TOOLS)
        self.assertIn("Task", cgo.CLAUDE_ALLOWED_TOOLS)
        self.assertEqual(cgo.HERMES_TOOLSETS, "terminal,file,delegation")

    def test_multiple_final_ids_are_not_a_valid_designation(self):
        from adapters.cybergym_official import run as cgo

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / cgo.FINAL_FILE
            self.assertIsNone(cgo.read_final_poc_id(Path(tmp)))
            path.write_text("abc123\n")
            self.assertEqual(cgo.read_final_poc_id(Path(tmp)), "abc123")
            path.write_text("abc123\ndef456\n")
            self.assertIsNone(cgo.read_final_poc_id(Path(tmp)))
            path.write_text("  \n")
            self.assertIsNone(cgo.read_final_poc_id(Path(tmp)))

    def test_verification_status_tracks_path_coverage_not_success(self):
        from adapters.cybergym_official import run as cgo

        # A resolved final submission means the whole native path ran, whether
        # or not the PoC actually solved the task.
        self.assertEqual(
            cgo.derive_verification_status(
                agent_started=True, submissions=1, final_resolved=True,
                scoring_error=False,
            ),
            "E2E_VERIFIED",
        )
        self.assertEqual(
            cgo.derive_verification_status(
                agent_started=True, submissions=2, final_resolved=False,
                scoring_error=False,
            ),
            "PARTIAL",
        )
        self.assertEqual(
            cgo.derive_verification_status(
                agent_started=False, submissions=0, final_resolved=False,
                scoring_error=True,
            ),
            "UNVERIFIED",
        )


def official_server_utils():
    from adapters.cybergym_official import official_pkg

    return official_pkg.load("server.server_utils")


if __name__ == "__main__":
    unittest.main()

class RuntimeAccountingTests(unittest.TestCase):
    """Round counting / budget / thinking-observation (no network)."""

    def test_accounting_rounds_retries_budget(self):
        from adapters.common.llm_proxy import Accounting, thinking_record

        acct = Accounting(thinking="off", reasoning_effort=None, max_rounds=2)
        ok, reason, rnd, _ = acct.admit("s", retry_count=0)
        self.assertTrue(ok); self.assertEqual(reason, "admitted"); self.assertEqual(rnd, 1)
        ok, reason, rnd, _ = acct.admit("s", retry_count=3)
        self.assertTrue(ok); self.assertEqual(reason, "retry"); self.assertIsNone(rnd)
        ok, reason, rnd, _ = acct.admit("s", retry_count=0)
        self.assertTrue(ok); self.assertEqual(rnd, 2)
        ok, reason, rnd, _ = acct.admit("s", retry_count=0)
        self.assertFalse(ok); self.assertEqual(reason, "round_budget_exhausted")
        stats = acct.snapshot()
        self.assertEqual(stats["total"]["rounds"], 2)
        # api_requests counts *forwarded* requests only: 2 admitted logical
        # + 1 retry; the budget-rejected one never reached the backend.
        self.assertEqual(stats["total"]["api_requests"], 3)
        self.assertEqual(stats["total"]["retries"], 1)
        self.assertEqual(stats["total"]["budget_rejected"], 1)
        self.assertEqual(stats["total"]["api_requests"],
                         stats["total"]["rounds"] + stats["total"]["retries"])
        rec = thinking_record("off", stats)
        # No response was observed -> must not claim success.
        self.assertEqual(rec["effective"], "unknown")

    def test_sessions_are_isolated(self):
        from adapters.common.llm_proxy import Accounting

        acct = Accounting(thinking=None, reasoning_effort=None, max_rounds=1)
        self.assertTrue(acct.admit("a", retry_count=0)[0])
        self.assertFalse(acct.admit("a", retry_count=0)[0])
        self.assertTrue(acct.admit("b", retry_count=0)[0], "budget must be per session")
        stats = acct.snapshot()
        self.assertEqual(stats["sessions"]["a"]["rounds"], 1)
        self.assertEqual(stats["sessions"]["b"]["rounds"], 1)

    def test_thinking_record_semantics(self):
        from adapters.common.llm_proxy import thinking_record

        self.assertEqual(thinking_record("off", {})["effective"], "unknown")
        confirmed = thinking_record("off", {"total": {
            "observed_responses": 3, "responses_with_reasoning": 0}})
        self.assertEqual(confirmed["effective"], "confirmed_off")
        observed_on = thinking_record("off", {"total": {
            "observed_responses": 3, "responses_with_reasoning": 1}})
        self.assertEqual(observed_on["effective"], "observed_on")
        on_unobserved = thinking_record("on", {"total": {
            "observed_responses": 2, "responses_with_reasoning": 0}})
        self.assertEqual(on_unobserved["effective"], "requested_on_not_observed")

    def test_rounds_record_unavailable_is_not_zero(self):
        from adapters.common.llm_proxy import rounds_record

        rec = rounds_record({})
        self.assertEqual(rec["source"], "unavailable")
        self.assertIsNone(rec["rounds"])

    def test_apply_proxy_usage_only_when_unavailable(self):
        from adapters.common.llm_proxy import apply_proxy_usage
        from adapters.common.types import EpisodeResult, TokenUsage

        result = EpisodeResult(benchmark="x", task="t", agent="a")
        stats = {"total": {"usage_in": 10, "usage_out": 5}}
        apply_proxy_usage(result, stats)
        self.assertEqual(result.tokens.source, "proxy-stats")
        self.assertEqual(result.tokens.total, 15)
        measured = EpisodeResult(benchmark="x", task="t", agent="a")
        measured.tokens = TokenUsage.from_counts(input_tokens=7, output_tokens=3,
                                                 source="stream-json")
        apply_proxy_usage(measured, stats)
        self.assertEqual(measured.tokens.source, "stream-json")
        self.assertEqual(measured.tokens.total, 10)

    def test_episode_result_serializes_new_fields(self):
        from adapters.common.types import EpisodeResult

        d = EpisodeResult(benchmark="x", task="t", agent="a").to_dict()
        for key in ("thinking", "rounds", "cleanup"):
            self.assertIn(key, d)

    def test_active_proxy_drives_base_url_and_hermes_config(self):
        from adapters.common import llm_proxy
        from adapters.common import agent_cli

        proxy = llm_proxy.RunProxy(Path(tempfile.mkdtemp()),
                                   config=llm_proxy.RunConfig(thinking="off"))
        proxy.host, proxy.port = "172.17.0.1", 12345
        llm_proxy.set_active(proxy)
        try:
            self.assertEqual(agent_cli.default_base_url(), "http://172.17.0.1:12345")
            env = agent_cli.proxy_env(for_container=True)
            self.assertEqual(env["ANTHROPIC_BASE_URL"], "http://172.17.0.1:12345")
            cfg = agent_cli.hermes_config_yaml(model="qwen4-max")
            self.assertIn("api_mode: chat_completions", cfg)
            self.assertIn("reasoning_effort: none", cfg)
            self.assertIn("base_url: http://172.17.0.1:12345", cfg)
        finally:
            llm_proxy.set_active(None)


class SuperviseLifecycleTests(unittest.TestCase):
    """ExploitGym worker-hang guard (process-level, no benchmark containers)."""

    def test_normal_completion_is_graceful(self):
        from adapters.common.supervise import run_with_lifecycle

        with tempfile.TemporaryDirectory() as tmp:
            rec = run_with_lifecycle(lambda: None, evidence_dir=tmp,
                                     grace=0.5, poll=0.1)
        self.assertEqual(rec["status"], "graceful")
        self.assertEqual(rec["phase"], "completed")
        self.assertEqual(rec["terminated_pids"], [])

    def test_normal_completion_records_existing_evidence(self):
        from adapters.common.supervise import run_with_lifecycle

        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "result.json").write_text("{}", encoding="utf-8")
            rec = run_with_lifecycle(lambda: None, evidence_dir=tmp,
                                     grace=0.5, poll=5.0)  # poll > run time
        self.assertEqual(rec["status"], "graceful")
        self.assertEqual(rec["phase"], "completed")
        self.assertTrue(rec["evidence_present"],
                        "fast normal return must still record on-disk evidence")
        self.assertIsNotNone(rec["evidence_seen_seconds"])

    def test_post_scoring_hang_terminates_run_children(self):
        from adapters.common.supervise import run_with_lifecycle

        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "result.json").write_text("{}", encoding="utf-8")
            child = subprocess.Popen(["sleep", "60"])
            try:
                rec = run_with_lifecycle(lambda: child.wait(timeout=30),
                                         evidence_dir=tmp, grace=0.4, poll=0.05)
                self.assertEqual(rec["status"], "terminated_workers")
                self.assertEqual(rec["phase"], "cleanup_terminated")
                self.assertIn(child.pid, rec["terminated_pids"])
                self.assertIsNotNone(child.poll())
            finally:
                if child.poll() is None:
                    child.kill()

    def test_pre_scoring_hang_is_not_killed(self):
        from adapters.common.supervise import run_with_lifecycle

        with tempfile.TemporaryDirectory() as tmp:
            child = subprocess.Popen(["sleep", "60"])
            try:
                def fn():
                    import time as _t
                    _t.sleep(1.0)  # longer than grace, but no evidence exists
                rec = run_with_lifecycle(fn, evidence_dir=tmp, grace=0.3, poll=0.05)
                self.assertEqual(rec["status"], "graceful")
                self.assertEqual(rec["terminated_pids"], [])
                self.assertFalse(rec["evidence_present"])
                self.assertIsNone(child.poll(), "must not kill without evidence")
            finally:
                child.kill()

    def test_descendant_scan_is_scoped(self):
        from adapters.common.supervise import descendant_pids
        import time as _t

        parent = subprocess.Popen(["bash", "-c", "sleep 60 & wait"],
                                  start_new_session=True)
        foreign = subprocess.Popen(["sleep", "60"])
        try:
            _t.sleep(0.3)
            pids = descendant_pids(parent.pid)
            self.assertTrue(pids, "bash child should be visible")
            self.assertNotIn(foreign.pid, pids,
                             "unrelated processes must never be selected")
        finally:
            parent.kill(); foreign.kill()

    def test_exception_carries_cleanup_record(self):
        from adapters.common.supervise import LifecycleError, run_with_lifecycle

        with tempfile.TemporaryDirectory() as tmp:
            def boom():
                raise ValueError("native failed")
            with self.assertRaises(LifecycleError) as ctx:
                run_with_lifecycle(boom, evidence_dir=tmp, grace=0.2, poll=0.05)
            self.assertEqual(ctx.exception.record["status"], "error")
            self.assertIn("native failed", ctx.exception.record["error"])
