"""The comparison arm installs tooling; it must not hand back a patch.

The 39-domain public_hosts projection is kept for reference, but the
tooling-only arm needs a list where every entry is justified by "this is
where a package manager fetches binaries". Anything that can serve an
upstream fix, a patch tarball or an arbitrary repository is out.
"""
from __future__ import annotations

from pathlib import Path

from adapters.common import network_policy as np

REPO = Path(__file__).resolve().parents[1]
TOOLING = REPO / "configs" / "eval_tooling_allowlist.txt"


def test_tooling_allowlist_is_the_minimal_set():
    assert TOOLING.is_file()
    domains = np.domains(TOOLING)
    assert set(domains) == {
        "snapshot-cloudflare.debian.org",
        "pypi.org",
        "files.pythonhosted.org",
    }, domains


def test_tooling_allowlist_excludes_every_patch_and_exploit_source():
    domains = set(np.domains(TOOLING))
    for excluded in (
        # generic mirrors: Kali exploitdb, upstream git mirrors
        "mirrors.aliyun.com",
        "mirrors.cloud.aliyuncs.com",
        "mirrors.tuna.tsinghua.edu.cn",
        "mirrors.ustc.edu.cn",
        # upstream patched sources
        "nodejs.org",              # full V8 source
        "mirrors.edge.kernel.org",  # kernel tarballs and patches
        "ftp.gnu.org",
        "download.savannah.gnu.org",
        "bellard.org",
        "goproxy.cn",              # arbitrary GitHub repos
        # user-uploaded registries
        "registry.npmjs.org",
        "nodejs.org",
        "crates.io",
        "static.crates.io",
        "index.crates.io",
        "sh.rustup.rs",
        "conda.anaconda.org",
        "repo.anaconda.com",
        "repo.maven.apache.org",
        "services.gradle.org",
        # distro releases that are not the EB image base
        "deb.debian.org",
        "security.debian.org",
        "archive.ubuntu.com",
        "security.ubuntu.com",
        "ports.ubuntu.com",
        "archive.debian.org",
        # model gateways: the container reaches the model via the host proxy
        "ws-qnq6082x5rxrhk3z.cn-beijing.maas.aliyuncs.com",
        "qwen-invite.cn-beijing.maas.aliyuncs.com",
    ):
        assert excluded not in domains, f"{excluded} must not be in the tooling arm"


def test_tooling_record_is_invertible(tmp_path):
    rec = np.policy_record(TOOLING)
    assert rec["domains"] == np.domains(TOOLING)
    assert rec["domain_count"] == len(rec["domains"])
    assert len(rec["sha256"]) == 64