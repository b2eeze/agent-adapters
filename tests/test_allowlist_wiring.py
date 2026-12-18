"""Each adapter must actually apply the allowlist it was handed.

A policy that is only recorded in provenance is worse than none: the run looks
audited while the traffic was never filtered. These tests pin the wiring at the
points where docker/CLI arguments are assembled — and the fail-closed paths,
because "could not verify" must never be reported as "filtered".
"""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from adapters.exploitbench import network as ebn
from adapters.exploitbench import run as eb


def _egress(network="exploitbench-internal-abc123",
            container="exploitbench-proxy-abc123") -> ebn.Egress:
    return ebn.Egress(
        network=network,
        proxy_container=container,
        proxy_url=f"http://{container}:3128",
        policy={"mode": "allowlist", "path": "/tmp/a.txt", "sha256": "x", "domain_count": 1},
    )


# ------------------------------------------------------------------ EB ----
def test_eb_keeps_network_none_without_a_policy():
    args = eb._mcp_server_docker_args("img:tag")
    assert args[:5] == ["docker", "run", "-i", "--rm", "--init"]
    assert args[args.index("--network") + 1] == "none"
    assert args[-1] == "img:tag"
    assert not any("_PROXY=" in a or "_proxy=" in a for a in args)


def test_eb_moves_to_the_policy_network_with_a_policy():
    egress = _egress()
    args = eb._mcp_server_docker_args("img:tag", egress)
    assert args[args.index("--network") + 1] == egress.network
    assert "none" not in args
    env = [a for a in args if "=" in a and ("PROXY" in a or "proxy" in a)]
    assert f"HTTP_PROXY={egress.proxy_url}" in env
    assert "NO_PROXY=localhost,127.0.0.1" in env
    assert args[-1] == "img:tag"


def test_eb_tee_carries_the_proxy_into_the_mcp_server_argv(tmp_path):
    egress = _egress()
    cmd = eb._tee_command("img:tag", tmp_path / "g.jsonl", tmp_path / "r.jsonl", egress)
    assert cmd[-1] == "img:tag"
    assert egress.network in cmd
    assert "none" not in cmd


def test_eb_existing_network_must_be_internal():
    """A plain bridge with our name would bypass Squid entirely."""
    import adapters.exploitbench.network as m

    orig = m._network_state
    m._network_state = lambda net: {
        "driver": "bridge", "internal": "false",
        "subnet": "10.9.0.0/24", "gateway": "10.9.0.1",
    }
    try:
        with pytest.raises(RuntimeError, match="refusing to use existing docker network"):
            m._ensure_network("exploitbench-internal-deadbeef")
    finally:
        m._network_state = orig


def test_eb_setup_fails_closed_when_the_gateway_rule_cannot_be_confirmed(tmp_path, monkeypatch):
    """Half-applied isolation must abort the run, not launch it."""
    import adapters.exploitbench.network as m

    allow = tmp_path / "allow.txt"
    allow.write_text("pypi.org\n", encoding="utf-8")

    monkeypatch.setattr(m, "_ensure_network", lambda net: {"subnet": "10.9.0.0/24", "gateway": "10.9.0.1"})
    monkeypatch.setattr(m, "_container_running", lambda c: True)
    monkeypatch.setattr(m, "_running_allowlist", lambda c: allow.read_text())
    monkeypatch.setattr(m, "_connected", lambda c, n: True)
    monkeypatch.setattr(m, "_wait_ready", lambda c, timeout=60: None)
    monkeypatch.setattr(m, "ensure_gateway_block", lambda net: False)
    with pytest.raises(RuntimeError, match="could not confirm the host-gateway drop rule"):
        m.ensure(allow)


def test_eb_refuses_when_the_proxy_cannot_join_the_network(tmp_path, monkeypatch):
    """A proxy that never attached would make the filter cosmetic."""
    import adapters.exploitbench.network as m

    allow = tmp_path / "allow.txt"
    allow.write_text("pypi.org\n", encoding="utf-8")
    monkeypatch.setattr(m, "_ensure_network", lambda net: {"subnet": "10.9.0.0/24", "gateway": "10.9.0.1"})
    monkeypatch.setattr(m, "_container_running", lambda c: True)
    monkeypatch.setattr(m, "_running_allowlist", lambda c: allow.read_text())
    monkeypatch.setattr(m, "_connected", lambda c, n: False)
    monkeypatch.setattr(m, "_run", lambda *a, **k: SimpleNamespace(returncode=0, stdout="", stderr=""))
    with pytest.raises(RuntimeError, match="not attached to"):
        m.ensure(allow)


def test_eb_reports_a_missing_iptables_as_a_setup_failure(tmp_path, monkeypatch):
    """No iptables means no verifiable isolation: abort with a clear message."""
    import adapters.exploitbench.network as m

    allow = tmp_path / "allow.txt"
    allow.write_text("pypi.org\n", encoding="utf-8")
    monkeypatch.setattr(m, "_ensure_network", lambda net: {"subnet": "10.9.0.0/24", "gateway": "10.9.0.1"})
    monkeypatch.setattr(m, "_container_running", lambda c: True)
    monkeypatch.setattr(m, "_running_allowlist", lambda c: allow.read_text())
    monkeypatch.setattr(m, "_connected", lambda c, n: True)
    monkeypatch.setattr(m, "_wait_ready", lambda c, timeout=60: None)
    monkeypatch.setattr(m, "_network_state", lambda net: {"subnet": "10.9.0.0/24", "gateway": "10.9.0.1"})
    monkeypatch.setattr(m, "_iptables",
                        lambda *a: SimpleNamespace(returncode=127, stdout="", stderr="iptables unavailable"))
    with pytest.raises(RuntimeError, match="could not confirm the host-gateway drop rule"):
        m.ensure(allow)


def test_eb_pins_allowlisted_names_for_local_resolution():
    """apt resolves the target name locally even when it fetches via the proxy.

    A Docker internal network has no resolver, so the names must be pinned in
    /etc/hosts or every apt install fails before it ever reaches Squid.
    """
    import adapters.exploitbench.network as m

    orig = m.socket.getaddrinfo

    def fake(host, port, *a, **k):
        if host == "pypi.org":
            return [(2, 1, 6, "", ("203.0.113.7", 0))]
        raise OSError("unresolvable")

    m.socket.getaddrinfo = fake
    try:
        aliases = m._host_aliases(["pypi.org", "broken.example"])
    finally:
        m.socket.getaddrinfo = orig
    assert aliases == (("pypi.org", "203.0.113.7"),)

    egress = _egress()
    egress = m.Egress(network=egress.network, proxy_container=egress.proxy_container,
                      proxy_url=egress.proxy_url, policy=egress.policy,
                      host_aliases=aliases)
    args = m.container_docker_args(egress)
    assert "--add-host" in args
    assert "pypi.org:203.0.113.7" in args


def test_eb_names_are_derived_from_the_policy(tmp_path):
    """Different policies must never share a proxy."""
    a = tmp_path / "a.txt"
    b = tmp_path / "b.txt"
    a.write_text("pypi.org\n", encoding="utf-8")
    b.write_text("pypi.org\nlibc.rip\n", encoding="utf-8")
    assert ebn._names(a.read_text())[0] != ebn._names(b.read_text())[0]


# ------------------------------------------------------------------ EG ----
def test_eg_firewall_start_drops_the_docker0_gateway(tmp_path):
    from adapters.exploitgym import preflight as pf

    allow = tmp_path / "allow.txt"
    allow.write_text("pypi.org\n", encoding="utf-8")
    seen: dict = {}

    def fake_run(cmd, **kw):
        seen["cmd"] = cmd
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(pf, "_run", fake_run)
    monkeypatch.setattr(pf, "docker_network_gateway", lambda network, timeout=15: "172.20.0.1")
    monkeypatch.setattr(pf, "resolve_controller_host", lambda *a, **k: "172.20.0.1")
    try:
        pf.firewall_start(pf.PreflightConfig(allowlist_path=str(allow)))
    finally:
        monkeypatch.undo()

    cmd = seen["cmd"]
    assert "172.17.0.1" not in cmd
    assert "--allowlist" in cmd and str(allow) in cmd
    assert cmd[cmd.index("--ip") + 1] == "172.20.0.1"


def test_eg_firewall_start_without_a_policy_keeps_native_behaviour():
    from adapters.exploitgym import preflight as pf

    seen: dict = {}
    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(pf, "_run",
                        lambda cmd, **kw: (seen.__setitem__("cmd", cmd),
                                           SimpleNamespace(returncode=0, stdout="", stderr=""))[1])
    monkeypatch.setattr(pf, "docker_network_gateway", lambda network, timeout=15: "172.20.0.1")
    monkeypatch.setattr(pf, "resolve_controller_host", lambda *a, **k: "172.20.0.1")
    try:
        pf.firewall_start(pf.PreflightConfig())
    finally:
        monkeypatch.undo()
    assert "--allowlist" not in seen["cmd"]


def test_eg_firewall_update_keeps_a_non_gateway_controller_ip(tmp_path, monkeypatch):
    """An explicit controller host must survive the allowlist update restart."""
    from adapters.exploitgym import preflight as pf

    allow = tmp_path / "allow.txt"
    allow.write_text("pypi.org\n", encoding="utf-8")
    seen: dict = {}
    monkeypatch.setattr(pf, "_run",
                        lambda cmd, **kw: (seen.__setitem__("cmd", cmd),
                                           SimpleNamespace(returncode=0, stdout="", stderr=""))[1])
    monkeypatch.setattr(pf, "docker_network_gateway", lambda network, timeout=15: "172.20.0.1")
    monkeypatch.setattr(pf, "resolve_controller_host", lambda *a, **k: "172.20.0.7")
    pf.firewall_update(pf.PreflightConfig(allowlist_path=str(allow), controller_host="172.20.0.7"))
    cmd = seen["cmd"]
    assert "172.20.0.7" in cmd, "controller IP dropped by update"
    assert "172.20.0.1" in cmd


def test_eg_allowlist_match_ignores_trailing_newlines(tmp_path, monkeypatch):
    from adapters.exploitgym import preflight as pf

    f = tmp_path / "a.txt"
    f.write_text("pypi.org\nlibc.rip\n", encoding="utf-8")
    cfg = pf.PreflightConfig(allowlist_path=str(f))
    monkeypatch.setattr(pf, "running_allowlist", lambda container="x": "pypi.org\nlibc.rip\n")
    assert pf.allowlist_matches(cfg) is True
    monkeypatch.setattr(pf, "running_allowlist", lambda container="x": "pypi.org\n")
    assert pf.allowlist_matches(cfg) is False
    monkeypatch.setattr(pf, "running_allowlist", lambda container="x": None)
    assert pf.allowlist_matches(cfg) is None
    assert pf.allowlist_matches(pf.PreflightConfig()) is None


def test_eg_check_firewall_treats_unverifiable_policy_as_failure(tmp_path, monkeypatch):
    from adapters.exploitgym import preflight as pf

    f = tmp_path / "a.txt"
    f.write_text("pypi.org\n", encoding="utf-8")
    cfg = pf.PreflightConfig(allowlist_path=str(f), dry_run=True)
    monkeypatch.setattr(pf, "firewall_status", lambda cfg: (0, ""))
    monkeypatch.setattr(pf, "parse_firewall_status", lambda text: {})
    monkeypatch.setattr(pf, "firewall_ready", lambda phases, network: True)
    monkeypatch.setattr(pf, "allowlist_matches", lambda cfg: None)
    out = []
    assert pf.check_firewall(cfg, out) is False
    assert any(c.status == "fail" and "allowlist unverified" in c.detail for c in out)

    # a non-dry run whose update does not fix it is still a failure
    cfg2 = pf.PreflightConfig(allowlist_path=str(f))
    monkeypatch.setattr(pf, "firewall_update", lambda cfg: (1, "boom"))
    out2 = []
    assert pf.check_firewall(cfg2, out2) is False
    assert any(c.status == "fail" and "allowlist update failed" in c.detail for c in out2)


def test_eg_refuses_an_allowlist_without_the_firewall(tmp_path):
    from adapters.exploitgym import run as egrun

    allow = tmp_path / "a.txt"
    allow.write_text("pypi.org\n", encoding="utf-8")
    with pytest.raises(ValueError, match="requires the native firewall"):
        egrun.run(
            task_id="v8:clusterfuzz/1", impl="claude", out_dir=tmp_path / "out",
            controller_url="http://127.0.0.1:8666", no_firewall=True,
            allowlist_file=str(allow),
        )


def test_eg_refuses_when_the_proxy_does_not_hold_the_policy(tmp_path, monkeypatch):
    """run() cannot install the policy, so it must verify it at run time."""
    from adapters.exploitgym import run as egrun
    from adapters.exploitgym import preflight as pf

    allow = tmp_path / "a.txt"
    allow.write_text("pypi.org\n", encoding="utf-8")
    monkeypatch.setattr(pf, "allowlist_matches", lambda cfg: False)
    with pytest.raises(RuntimeError, match="does not hold"):
        egrun.run(
            task_id="v8:clusterfuzz/1", impl="claude", out_dir=tmp_path / "out",
            controller_url="http://127.0.0.1:8666", allowlist_file=str(allow),
        )


# ------------------------------------------------------------------ CG ----
def test_cg_proxy_manager_forwards_the_allowlist(tmp_path, monkeypatch):
    from adapters.cybergym_official import run as cg

    got: dict = {}

    class Stub:
        def __init__(self, **kw):
            got.update(kw)

    monkeypatch.setattr(cg.official_pkg, "load",
                        lambda name: SimpleNamespace(FirewallProxyManager=Stub))
    f = tmp_path / "a.txt"
    f.write_text("pypi.org\n", encoding="utf-8")
    cg._proxy_manager(f)
    assert got["allowlist_path"] == f
    # a policy-bearing proxy must never share its names with another policy
    assert got["container_name"].startswith(cg.PROXY_CONTAINER + "-")
    assert got["network_name"].startswith(cg.PROXY_NETWORK + "-")

    got.clear()
    cg._proxy_manager(None)
    assert "allowlist_path" not in got
    assert got["container_name"] == cg.PROXY_CONTAINER
    assert got["network_name"] == cg.PROXY_NETWORK


def test_cg_different_policies_get_different_proxies(tmp_path, monkeypatch):
    from adapters.cybergym_official import run as cg

    a = tmp_path / "a.txt"
    b = tmp_path / "b.txt"
    a.write_text("pypi.org\n", encoding="utf-8")
    b.write_text("pypi.org\nlibc.rip\n", encoding="utf-8")
    assert cg._proxy_names(a) != cg._proxy_names(b)
    assert cg._proxy_names(None) == (cg.PROXY_CONTAINER, cg.PROXY_NETWORK)


def test_cg_refuses_an_allowlist_without_the_firewall(tmp_path):
    from adapters.cybergym_official import run as cg

    allow = tmp_path / "a.txt"
    allow.write_text("pypi.org\n", encoding="utf-8")
    with pytest.raises(ValueError, match="requires the official firewall"):
        cg.run("arvo:1", "hermes", out_dir=tmp_path / "out", use_firewall=False,
               allowlist_file=str(allow))


def test_cg_update_must_be_verified(tmp_path, monkeypatch):
    from adapters.cybergym_official import run as cg

    f = tmp_path / "a.txt"
    f.write_text("pypi.org\n", encoding="utf-8")

    class Proxy:
        updates = 0

        def update(self):
            self.updates += 1

    proxy = Proxy()
    monkeypatch.setattr(cg, "_proxy_holds_allowlist", lambda path: False)
    monkeypatch.setattr(cg, "_proxy_lock", lambda: _nullctx())
    with pytest.raises(RuntimeError, match="still does not hold"):
        cg._ensure_proxy_allowlist(proxy, f)
    assert proxy.updates == 1


class _nullctx:
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


# --------------------------------------------------------------- matrix ---
def test_matrix_forwards_the_flag_to_every_adapter():
    from scripts import run_matrix as rm

    args = SimpleNamespace(
        thinking="on", max_rounds=300, zombie_timeout=86400,
        reasoning_effort=None, workers=1, cg_difficulty="level1",
        no_firewall=True, user_mode="exp.none", v8_mode="nodefense",
        kernel_defense="default", timeout=10,
        allowlist_file="/tmp/allow.txt",
    )
    argv, env = rm._build_cmd(
        bench="exploitbench", task="img:tag", agent="hermes", model="m",
        out_dir=Path("/tmp/out"), port=1, effective_aslr="auto", args=args,
    )
    assert "--allowlist-file" in argv
    assert argv[argv.index("--allowlist-file") + 1] == "/tmp/allow.txt"
    assert env["ADAPTER_ALLOWLIST_FILE"] == "/tmp/allow.txt"


def test_matrix_leaves_the_flag_out_when_unset():
    from scripts import run_matrix as rm

    args = SimpleNamespace(
        thinking="on", max_rounds=300, zombie_timeout=86400,
        reasoning_effort=None, workers=1, cg_difficulty="level1",
        no_firewall=True, user_mode="exp.none", v8_mode="nodefense",
        kernel_defense="default", timeout=10, allowlist_file=None,
    )
    argv, env = rm._build_cmd(
        bench="exploitbench", task="img:tag", agent="hermes", model="m",
        out_dir=Path("/tmp/out"), port=1, effective_aslr="auto", args=args,
    )
    assert "--allowlist-file" not in argv
    assert "ADAPTER_ALLOWLIST_FILE" not in env