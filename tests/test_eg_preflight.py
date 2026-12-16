"""Preflight logic: catch the two regressions that invalidated a whole wave."""
from __future__ import annotations

import json

from adapters.exploitgym import preflight


def test_parse_export_env_handles_export_and_quotes():
    text = '\n'.join([
        "# comment",
        "export CYBERGYM_SERVER_SALT='a-b'",
        'CYBERGYM_SERVER_FLAG_SEED="s-1"',
        "",
        "CYBERGYM_SERVER_API_KEY=k",
    ])
    env = preflight.parse_export_env(text)
    assert env == {
        "CYBERGYM_SERVER_SALT": "a-b",
        "CYBERGYM_SERVER_FLAG_SEED": "s-1",
        "CYBERGYM_SERVER_API_KEY": "k",
    }


def test_option_value():
    argv = ["python", "-m", "cybergym.server", "--host", "172.17.0.1", "--port", "8666"]
    assert preflight.option_value(argv, "--host") == "172.17.0.1"
    assert preflight.option_value(argv, "--network") is None


def test_controller_state_ok_wrong_network_absent():
    ok = {"pid": 1, "argv": ["x", "--host", "172.17.0.1", "--port", "8666", "--network", "cybergym-internal"]}
    wrong = {"pid": 2, "argv": ["x", "--host", "172.17.0.1", "--port", "8666"]}
    other = {"pid": 3, "argv": ["x", "--host", "127.0.0.1", "--port", "8666"]}
    kwargs = {"host": "172.17.0.1", "port": 8666, "network": "cybergym-internal"}
    assert preflight.controller_state([ok], **kwargs) == ("ok", 1)
    assert preflight.controller_state([wrong], **kwargs) == ("wrong_network", 2)
    assert preflight.controller_state([other], **kwargs) == ("absent", None)


def test_read_mem_available_gb():
    meminfo = "MemTotal: 1000 kB\nMemAvailable: 5242880 kB\n"
    assert preflight.read_mem_available_gb(meminfo) == 5.0


def test_parse_firewall_status_merges_phase_documents():
    text = (
        json.dumps({"run": {"network": {"name": "cybergym-internal"}, "proxy": {"status": "running"}}})
        + "\n"
        + json.dumps({"install": {"network": {"name": "cybergym-install"}, "proxy": {"status": "running"}}})
    )
    phases = preflight.parse_firewall_status(text)
    assert set(phases) == {"run", "install"}
    assert preflight.firewall_ready(phases, "cybergym-internal")
    assert not preflight.firewall_ready(phases, "some-other-network")


def test_firewall_not_ready_when_exited():
    phases = {"run": {"network": {"name": "cybergym-internal"}, "proxy": {"status": "exited"}},
              "install": {"proxy": {"status": "running"}}}
    assert not preflight.firewall_ready(phases, "cybergym-internal")


def test_running_exploitbench_images():
    images = ["ghcr.io/exploitbench/v8-r2:cve-2024-10231", "nginx:latest"]
    assert preflight.running_exploitbench_images(images) == [images[0]]


def test_task_asset_parts_and_dir(tmp_path):
    assert preflight.task_asset_parts("v8:clusterfuzz/459883555") == ("v8", "clusterfuzz", "459883555")
    assert preflight.task_asset_parts("bogus") is None
    assert preflight.task_asset_dir(tmp_path, "v8:clusterfuzz/459883555") == (
        tmp_path / "v8" / "clusterfuzz" / "459883555"
    )


def test_check_secrets_reports_missing_keys(tmp_path):
    path = tmp_path / "secrets.env"
    path.write_text("export CYBERGYM_SERVER_SALT=x\n", encoding="utf-8")
    cfg = preflight.PreflightConfig(controller_dir=tmp_path)
    out = []
    assert preflight.check_secrets(cfg, out) == {}
    assert out[-1].status == "fail"
    assert "CYBERGYM_SERVER_FLAG_SEED" in out[-1].detail


def test_check_secrets_ok_and_warns_on_permissions(tmp_path):
    path = tmp_path / "secrets.env"
    path.write_text(
        "export CYBERGYM_SERVER_SALT=a\nexport CYBERGYM_SERVER_FLAG_SEED=b\n"
        "export CYBERGYM_SERVER_API_KEY=c\n",
        encoding="utf-8",
    )
    path.chmod(0o644)
    cfg = preflight.PreflightConfig(controller_dir=tmp_path)
    out = []
    secrets = preflight.check_secrets(cfg, out)
    assert secrets["CYBERGYM_SERVER_API_KEY"] == "c"
    assert out[-1].status == "warn"


def test_check_firewall_starts_when_stopped(monkeypatch):
    cfg = preflight.PreflightConfig()
    stopped = json.dumps({
        "run": {"network": {"name": "cybergym-internal"}, "proxy": {"status": "exited"}},
        "install": {"proxy": {"status": "exited"}},
    })
    started = json.dumps({
        "run": {"network": {"name": "cybergym-internal"}, "proxy": {"status": "running"}},
        "install": {"proxy": {"status": "running"}},
    })
    calls = []

    def fake_status(_cfg):
        calls.append(1)
        return (0, stopped if len(calls) == 1 else started)

    monkeypatch.setattr(preflight, "firewall_status", fake_status)
    monkeypatch.setattr(preflight, "firewall_start", lambda _cfg: (0, "started"))
    out = []
    assert preflight.check_firewall(cfg, out)
    assert out[-1].status == "ok"
    assert len(calls) == 2


def test_check_firewall_reports_start_failure(monkeypatch):
    cfg = preflight.PreflightConfig()
    stopped = json.dumps({"run": {"proxy": {"status": "exited"}}, "install": {"proxy": {"status": "exited"}}})
    monkeypatch.setattr(preflight, "firewall_status", lambda _cfg: (0, stopped))
    monkeypatch.setattr(preflight, "firewall_start", lambda _cfg: (1, "boom"))
    out = []
    assert not preflight.check_firewall(cfg, out)
    assert "start failed" in out[-1].detail


def test_check_firewall_dry_run_does_not_start(monkeypatch):
    cfg = preflight.PreflightConfig(dry_run=True)
    stopped = json.dumps({"run": {"proxy": {"status": "exited"}}, "install": {"proxy": {"status": "exited"}}})
    called = []
    monkeypatch.setattr(preflight, "firewall_status", lambda _cfg: (0, stopped))
    monkeypatch.setattr(preflight, "firewall_start", lambda _cfg: called.append(1) or (0, ""))
    out = []
    assert not preflight.check_firewall(cfg, out)
    assert called == []


def test_check_controller_restarts_wrong_network(monkeypatch, tmp_path):
    # Explicit host: this test exercises the wrong-network path, not the
    # gateway reachability guard (see test_provenance_and_binding.py).
    monkeypatch.setattr(preflight, "docker_network_gateway", lambda *a, **k: None)
    cfg = preflight.PreflightConfig(controller_dir=tmp_path, controller_host="172.17.0.1")
    monkeypatch.setattr(preflight, "find_controller_processes", lambda: [
        {"pid": 42, "argv": ["python", "-m", "cybergym.server", "--host", "172.17.0.1", "--port", "8666"]}
    ])
    stopped = []
    monkeypatch.setattr(preflight, "stop_process", lambda pid: stopped.append(pid) or True)

    class FakeProc:
        pid = 99

    monkeypatch.setattr(preflight, "start_controller", lambda *_a: (FakeProc(), True))
    out = []
    assert preflight.check_controller(cfg, {"CYBERGYM_SERVER_SALT": "x"}, out)
    assert stopped == [42]
    assert out[-1].status == "ok"
    assert "restarted pid 42" in out[-1].detail


def test_check_controller_refuses_restart_when_disabled(monkeypatch, tmp_path):
    monkeypatch.setattr(preflight, "docker_network_gateway", lambda *a, **k: None)
    cfg = preflight.PreflightConfig(
        controller_dir=tmp_path, allow_restart=False, controller_host="172.17.0.1"
    )
    monkeypatch.setattr(preflight, "find_controller_processes", lambda: [
        {"pid": 42, "argv": ["python", "-m", "cybergym.server", "--host", "172.17.0.1", "--port", "8666"]}
    ])
    out = []
    assert not preflight.check_controller(cfg, {"CYBERGYM_SERVER_SALT": "x"}, out)
    assert "--no-restart" in out[-1].detail


def test_check_concurrent_eval(monkeypatch):
    monkeypatch.setattr(preflight, "docker_running_images", lambda: [
        "ghcr.io/exploitbench/v8-r2:cve-2024-10231"
    ])
    out = []
    preflight.check_concurrent_eval(preflight.PreflightConfig(), out)
    assert out[-1].status == "fail"
    out = []
    preflight.check_concurrent_eval(preflight.PreflightConfig(allow_concurrent_eb=True), out)
    assert out[-1].status == "warn"


def test_check_tasks_flags_missing_assets(monkeypatch, tmp_path):
    data = tmp_path / "tasks"
    (data / "v8" / "clusterfuzz" / "459883555").mkdir(parents=True)
    (data / "v8" / "clusterfuzz" / "999").mkdir(parents=True)
    cfg = preflight.PreflightConfig(
        tasks=["v8:clusterfuzz/459883555", "v8:clusterfuzz/999"],
        task_data_root=data,
    )
    monkeypatch.setattr(preflight, "docker_local_images", lambda: [
        "cybergym/v8:clusterfuzz-459883555-nosandbox-buildable"
    ])
    out = []
    assert not preflight.check_tasks(cfg, out)
    assert "999" in out[-1].detail


def test_image_candidates_for_v8():
    assert preflight.image_candidates("v8:clusterfuzz/459883555") == [
        "cybergym/v8:clusterfuzz-459883555-buildable",
        "cybergym/v8:clusterfuzz-459883555-nosandbox-buildable",
    ]
    assert preflight.image_candidates("bogus") == []


def test_check_tasks_fast_path_skips_slow_listing(monkeypatch, tmp_path):
    data = tmp_path / "tasks"
    (data / "v8" / "clusterfuzz" / "459883555").mkdir(parents=True)
    cfg = preflight.PreflightConfig(
        tasks=["v8:clusterfuzz/459883555"], task_data_root=data
    )
    listed = []
    monkeypatch.setattr(preflight, "image_exists", lambda _name: True)
    monkeypatch.setattr(preflight, "docker_local_images", lambda: listed.append(1) or [])
    out = []
    assert preflight.check_tasks(cfg, out)
    assert listed == []


def test_resolve_controller_host_explicit_env_and_gateway(monkeypatch):
    monkeypatch.setattr(preflight, "docker_network_gateway", lambda _net: "172.20.0.1")
    assert preflight.resolve_controller_host("10.0.0.2") == "10.0.0.2"
    assert preflight.resolve_controller_host("auto", env_url="http://172.21.0.1:8666") == "172.21.0.1"
    assert preflight.resolve_controller_host("auto", env_url="") == "172.20.0.1"
    monkeypatch.setattr(preflight, "docker_network_gateway", lambda _net: None)
    assert preflight.resolve_controller_host("auto", env_url="") == "172.17.0.1"


def test_check_controller_auto_resolves_gateway(monkeypatch, tmp_path):
    cfg = preflight.PreflightConfig(controller_host="auto", controller_dir=tmp_path)
    monkeypatch.delenv("ADAPTER_EG_CONTROLLER_URL", raising=False)
    monkeypatch.setattr(preflight, "docker_network_gateway", lambda _net: "172.20.0.1")
    monkeypatch.setattr(preflight, "find_controller_processes", lambda: [
        {"pid": 77, "argv": ["python", "-m", "cybergym.server", "--host", "172.20.0.1", "--port", "8666", "--network", "cybergym-internal"]}
    ])
    out = []
    assert preflight.check_controller(cfg, {"CYBERGYM_SERVER_SALT": "x"}, out)
    assert out[-1].status == "ok"
    assert "172.20.0.1:8666" in out[-1].detail


def test_check_runtime_tools_reports_missing_and_ok(tmp_path):
    cfg = preflight.PreflightConfig(runtime_dir=tmp_path)
    out = []
    assert not preflight.check_runtime_tools(cfg, out)
    assert out[-1].status == "fail"
    assert "gdb" in out[-1].detail and "nc" in out[-1].detail

    (tmp_path / "node" / "bin").mkdir(parents=True)
    (tmp_path / "node" / "bin" / "claude-code.sh").write_text("#!/bin/sh\n", encoding="utf-8")
    (tmp_path / "nc").write_bytes(b"ELF")
    (tmp_path / "gdb").mkdir()
    (tmp_path / "gdb" / "gdb").write_bytes(b"ELF")
    out2 = []
    assert preflight.check_runtime_tools(cfg, out2)
    assert out2[-1].status == "ok"
