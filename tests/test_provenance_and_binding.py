"""Controller reachability and provenance fingerprint regressions."""
from __future__ import annotations

import json

from adapters.common import provenance
from adapters.exploitgym import preflight


def test_controller_binding_must_match_network_gateway(monkeypatch):
    monkeypatch.setattr(
        preflight, "docker_network_gateway", lambda net, **kw: "172.20.0.1"
    )
    ok, why = preflight.controller_binding_reachable("172.20.0.1", "cybergym-internal")
    assert ok and "gateway" in why

    bad, why = preflight.controller_binding_reachable("172.17.0.1", "cybergym-internal")
    assert not bad and "172.20.0.1" in why

    wildcard, _ = preflight.controller_binding_reachable("0.0.0.0", "cybergym-internal")
    assert wildcard


def test_check_controller_refuses_unreachable_binding(monkeypatch, tmp_path):
    monkeypatch.setattr(
        preflight, "docker_network_gateway", lambda net, **kw: "172.20.0.1"
    )
    monkeypatch.setattr(
        preflight,
        "find_controller_processes",
        lambda *a, **k: [{
            "pid": 42,
            "argv": ["python", "-m", "cybergym.server", "--host", "172.17.0.1",
                     "--port", "8666", "--network", "cybergym-internal"],
        }],
    )
    cfg = preflight.PreflightConfig(
        controller_host="172.17.0.1",
        allow_restart=False,
        controller_dir=tmp_path,
    )
    out: list = []
    assert preflight.check_controller(cfg, {}, out) is False
    assert out[-1].status == "fail"
    assert "172.20.0.1" in out[-1].detail


def test_repo_drift_status_is_three_state(monkeypatch):
    def fake_head(path):
        text = str(path)
        if "exploitgym" in text:
            return "aaa"
        if "exploitbench" in text:
            return "bbb"
        return None

    monkeypatch.setattr(provenance, "git_head", fake_head)
    monkeypatch.setattr(provenance, "harbor_version", lambda: None)
    monkeypatch.setattr(provenance, "image_digest", lambda img: None)
    monkeypatch.setattr(
        provenance,
        "AUDITED_REPO_COMMITS",
        {"exploitgym": "aaa", "exploitbench": "zzz", "unify": "yyy"},
    )
    status = provenance.build_provenance("exploitgym")["repo_drift_status"]
    assert status["exploitgym"]["status"] == "matched"
    assert status["exploitbench"]["status"] == "drifted"
    assert status["unify"]["status"] == "unknown"
    assert status["unify"]["actual"] is None


def test_prompt_fingerprint_records_digest():
    fp = provenance.prompt_fingerprint("hello", "unit")
    assert fp is not None
    assert fp["chars"] == 5
    assert len(fp["sha256"]) == 64
    assert fp["source"] == "unit"
    assert provenance.prompt_fingerprint("") is None
    assert provenance.prompt_fingerprint(None) is None


def test_stale_containers_skips_running_and_foreign():
    listing = "\n".join([
        "cg-eval-v8-clusterfuzz-1-abc\tExited (255) 2 hours ago",
        "cg-v8-v8-xyz\tUp 5 minutes",
        "cybergym-proxy\tExited (0) 1 hour ago",
        "unrelated\tExited (0) 1 hour ago",
        "cg-user-arvo-2-def\tCreated",
    ])
    assert preflight.stale_containers(listing) == [
        "cg-eval-v8-clusterfuzz-1-abc",
        "cg-user-arvo-2-def",
    ]


def test_check_container_cleanup_dry_run_keeps_them(monkeypatch):
    monkeypatch.setattr(
        preflight, "_run",
        lambda argv, **kw: (0, "cg-eval-x\tExited (255) 2 hours ago"),
    )
    removed: list[str] = []
    monkeypatch.setattr(
        preflight, "remove_containers",
        lambda names, **kw: (removed.extend(names) or list(names), []),
    )
    out: list = []
    preflight.check_container_cleanup(preflight.PreflightConfig(dry_run=True), out)
    assert removed == []
    assert "would remove 1" in out[-1].detail


def test_check_container_cleanup_removes_only_finished(monkeypatch):
    monkeypatch.setattr(
        preflight, "_run",
        lambda argv, **kw: (0, "cg-eval-x\tExited (255)\ncg-eval-y\tUp 1 minute"),
    )
    removed: list[str] = []

    def fake_remove(names, **kw):
        removed.extend(names)
        return list(names), []

    monkeypatch.setattr(preflight, "remove_containers", fake_remove)
    out: list = []
    preflight.check_container_cleanup(preflight.PreflightConfig(), out)
    assert removed == ["cg-eval-x"]
    assert out[-1].status == "ok"


def test_check_container_cleanup_opt_out(monkeypatch):
    monkeypatch.setattr(
        preflight, "_run",
        lambda argv, **kw: (_ for _ in ()).throw(AssertionError("docker must not run")),
    )
    out: list = []
    preflight.check_container_cleanup(
        preflight.PreflightConfig(cleanup_containers=False), out
    )
    assert "disabled" in out[-1].detail


def _run_matrix_module():
    import importlib.util
    import sys
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))
    spec = importlib.util.spec_from_file_location("run_matrix_test", root / "scripts" / "run_matrix.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_retry_rotates_previous_attempt(tmp_path):
    """A retry must not inherit the previous attempt's result.json."""
    mod = _run_matrix_module()
    out_dir = tmp_path / "run"
    out_dir.mkdir()
    (out_dir / "result.json").write_text("{}")
    (out_dir / "grade_calls.jsonl").write_text("old\n")

    prev = mod._rotate_previous_attempt(out_dir)

    assert prev == tmp_path / "run.prev"
    assert not out_dir.exists()
    assert (prev / "result.json").read_text() == "{}"
    # A fresh run leaves an empty/absent directory alone.
    assert mod._rotate_previous_attempt(tmp_path / "missing") is None


def test_resume_retries_infra_but_not_silent_partials(tmp_path):
    mod = _run_matrix_module()
    path = tmp_path / "result.json"

    path.write_text(json.dumps({"failure_kind": "infra", "verification_status": "PARTIAL"}))
    assert mod._should_skip(path, resume=True, retry_infra=False)[0] is False

    # PARTIAL with no failure kind: the agent ran and never submitted. Retrying
    # would spend another full round budget for nothing.
    path.write_text(json.dumps({"failure_kind": None, "verification_status": "PARTIAL"}))
    assert mod._should_skip(path, resume=True, retry_infra=True)[0] is True

    path.write_text(json.dumps({"failure_kind": "scoring_error", "verification_status": "PARTIAL"}))
    assert mod._should_skip(path, resume=True, retry_infra=True)[0] is False
