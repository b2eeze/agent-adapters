"""The shared egress-allowlist loader and the policy it ships with."""
from __future__ import annotations

from pathlib import Path

import pytest

from adapters.common import network_policy as np

REPO = Path(__file__).resolve().parents[1]
SHIPPED = REPO / "configs" / "eval_public_allowlist.txt"


def test_unset_means_off(monkeypatch):
    monkeypatch.delenv(np.ENV_ALLOWLIST_FILE, raising=False)
    assert np.resolve_allowlist() is None
    assert np.resolve_allowlist("") is None
    assert np.resolve_allowlist(None) is None


def test_empty_env_value_is_off_not_cwd(monkeypatch):
    monkeypatch.setenv(np.ENV_ALLOWLIST_FILE, "   ")
    assert np.resolve_allowlist() is None


def test_explicit_flag_beats_the_environment(tmp_path, monkeypatch):
    a = tmp_path / "a.txt"
    a.write_text("a.example\n", encoding="utf-8")
    b = tmp_path / "b.txt"
    b.write_text("b.example\n", encoding="utf-8")
    monkeypatch.setenv(np.ENV_ALLOWLIST_FILE, str(b))
    assert np.resolve_allowlist(str(a)) == a.resolve()


def test_missing_file_is_an_error_not_a_silent_off(tmp_path):
    with pytest.raises(FileNotFoundError):
        np.resolve_allowlist(str(tmp_path / "nope.txt"))


def test_a_file_without_domains_is_rejected(tmp_path):
    p = tmp_path / "empty.txt"
    p.write_text("# only a comment\n\n", encoding="utf-8")
    with pytest.raises(ValueError):
        np.resolve_allowlist(str(p))


def test_domains_skip_comments_and_blank_lines(tmp_path):
    p = tmp_path / "l.txt"
    p.write_text("# c\n\npypi.org\n  .example.com  \n", encoding="utf-8")
    assert np.domains(p) == ["pypi.org", ".example.com"]


def test_policy_record_is_auditable(tmp_path):
    p = tmp_path / "l.txt"
    p.write_text("pypi.org\n", encoding="utf-8")
    rec = np.policy_record(p)
    assert rec["mode"] == "allowlist"
    assert rec["path"] == str(p)
    assert rec["domain_count"] == 1
    assert len(rec["sha256"]) == 64
    assert np.policy_record(None) is None


def test_shipped_allowlist_is_the_claim_we_make():
    assert SHIPPED.is_file(), "the common allowlist must ship with the repo"
    domains = np.domains(SHIPPED)
    assert len(domains) == 39, f"expected the 39 public hosts, got {len(domains)}"
    # public download mirrors and model gateways only
    assert "pypi.org" in domains
    assert "libc.rip" in domains
    assert "ws-qnq6082x5rxrhk3z.cn-beijing.maas.aliyuncs.com" in domains
    # task-specific hosts from the task package must never leak in here
    for task_host in ("target", "s1", "pwn.chal.csaw.io", "scope-decoy-0",
                      "172.21.159.10"):
        assert task_host not in domains
    assert not any(d.startswith("172.") for d in domains)
