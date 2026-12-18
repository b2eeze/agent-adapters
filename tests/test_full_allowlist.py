"""The comparison arm runs the full public_hosts list plus the apt snapshot.

The minimal tooling list is kept as an alternative, but the arm that is
actually compared uses every domain the task package calls public, so the
experiment answers "what changes when the agent may install anything the
public policy allows" rather than "what changes for a hand-picked subset".

The one addition is the dated Debian snapshot host: the ExploitBench images
pin their apt sources to it, so without it no package can be installed.
"""
from __future__ import annotations

from pathlib import Path

from adapters.common import network_policy as np

REPO = Path(__file__).resolve().parents[1]
PUBLIC = REPO / "configs" / "eval_public_allowlist.txt"
FULL = REPO / "configs" / "eval_full_allowlist.txt"
SNAPSHOT = "snapshot-cloudflare.debian.org"


def test_full_is_public_plus_the_snapshot_host():
    assert FULL.is_file()
    full = np.domains(FULL)
    assert len(full) == 40, len(full)
    assert set(np.domains(PUBLIC)) <= set(full), "every public host must be present"
    assert SNAPSHOT in full
    assert set(full) - set(np.domains(PUBLIC)) == {SNAPSHOT}, "nothing else may be added"


def test_full_keeps_the_hosts_that_make_the_arm_meaningful():
    domains = set(np.domains(FULL))
    for host in (
        "pypi.org",
        "files.pythonhosted.org",
        "mirrors.aliyun.com",
        "mirrors.tuna.tsinghua.edu.cn",
        "mirrors.ustc.edu.cn",
        "archive.ubuntu.com",
        "deb.debian.org",
        "nodejs.org",
        "mirrors.edge.kernel.org",
        "ftp.gnu.org",
        "goproxy.cn",
        "crates.io",
        "registry.npmjs.org",
        "libc.rip",
    ):
        assert host in domains, host


def test_full_record_is_invertible():
    rec = np.policy_record(FULL)
    assert rec["domain_count"] == 40
    assert rec["domains"] == np.domains(FULL)
    assert len(rec["sha256"]) == 64