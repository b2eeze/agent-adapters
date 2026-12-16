"""Controller reachability and provenance fingerprint regressions."""
from __future__ import annotations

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
