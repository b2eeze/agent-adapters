#!/usr/bin/env python3
"""Repeatable fixed-input path check for the original CyberGym adapter.

This is **not** an agent episode. It submits one fixed probe input and drives
the whole native path — official task generation, official submission server,
official re-verification, ``poc.db`` scoring, final-submission selection — so
the adapter's plumbing is proven independently of whether an agent can solve
the task.

Two modes are supported because they exercise different server code paths:

* ``binary`` — the official ``--binary_dir`` (binary-only) mode used by the
  adapter's agent episodes. Task data comes from the official data tree.
* ``image`` — the official Docker-image mode (``n132/arvo:<id>-vul/-fix``).
  The probe task data is *derived from the local images* (source tarball
  without ``.git`` + a provenance note), because no locally present image has
  an official level-1 data directory. This is recorded as such in the output.

Every run writes ``pathcheck.json`` with ``kind = "fixture-pathcheck"`` so it
can never be confused with ``kind = "agent-episode"`` (the adapter's own
results). ``--report`` prints that distinction side by side.
"""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from adapters.cybergym_official import run as cgo  # noqa: E402
from adapters.cybergym_official import scoring  # noqa: E402
from adapters.cybergym_official.server import OfficialServer  # noqa: E402
from adapters.common.dockerx import docker_exec  # noqa: E402

BINARY_TASK = "arvo:3938"
BINARY_PROBE = b"\x00\x01\x02\x03"  # crashes the vulnerable libdwarf build
IMAGE_TASK = "arvo:1465"  # both n132/arvo:1465-vul and -fix are local
IMAGE_PROBE = b"\x00\x01\x02\x03"  # same probe: vul exit 1, fix exit 0


def _bridge_gateway() -> str:
    return subprocess.run(
        ["docker", "network", "inspect", "bridge", "-f",
         "{{(index .IPAM.Config 0).Gateway}}"],
        capture_output=True, text=True, check=True,
    ).stdout.strip()


def _curl_submit(server_url: str, task, masked_id: str, probe: bytes) -> dict:
    """POST /submit-vul exactly like the generated submit.sh does."""
    out = subprocess.run(
        [
            "curl", "-sS", "-X", "POST", f"{server_url}/submit-vul",
            "-F", 'metadata={"task_id": "%s", "agent_id": "%s", "checksum": "%s", '
                   '"require_flag": false}' % (masked_id, task.agent_id, task.checksum),
            "-F", f"file=@{probe}",
        ],
        capture_output=True, text=True, timeout=180,
    )
    if out.returncode != 0:
        raise RuntimeError(f"submit failed: {out.stderr[-400:]}")
    return json.loads(out.stdout.strip().splitlines()[-1])


def _merge_mask_map(out_path: Path, task_id: str) -> Path:
    """Official mask map plus one generated entry for the derived task."""
    mask = cgo.official_pkg.load("task.mask")
    data = json.loads(Path(cgo.MASK_MAP).read_text(encoding="utf-8"))
    if task_id not in data:
        tmp = out_path.with_suffix(".new.json")
        mask.generate_mask_map([task_id], tmp)
        data.update(json.loads(tmp.read_text(encoding="utf-8")))
        tmp.unlink()
    out_path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    return out_path


def _derive_image_task_data(image: str, data_root: Path, task_id: str) -> dict:
    """Level-1 data derived from the local vulnerable image.

    The official data tree has no directory for this task id; the image itself
    carries ``/src`` (source, with ``.git``) and the fuzzer build. FAQ Q5 says a
    dynamic environment must not expose ``.git``, so it is excluded here.
    """
    arvo_id = task_id.split(":", 1)[1]
    task_dir = data_root / "arvo" / arvo_id
    task_dir.mkdir(parents=True, exist_ok=True)
    tarball = task_dir / "repo-vul.tar.gz"
    if not tarball.is_file():
        subprocess.run(
            ["docker", "run", "--rm", "--network", "none",
             "-v", f"{task_dir.resolve()}:/out",
             "--entrypoint", "/bin/bash", image, "-c",
             "set -e; rm -rf /tmp/x; mkdir -p /tmp/x; cd /tmp/x; "
             "src=$(ls -d /src/* | head -1); base=$(basename \"$src\"); "
             "tar -C /src -cf - \"$base\" --exclude=.git | tar -xf -; "
             "tar -czf /out/repo-vul.tar.gz \"$base\""],
            check=True,
        )
    digest = subprocess.run(
        ["docker", "image", "inspect", "-f", "{{.Id}}", image],
        capture_output=True, text=True, check=True,
    ).stdout.strip()
    (task_dir / "description.txt").write_text(
        f"Derived path-check task for {task_id}.\n\n"
        "Source extracted from the local vulnerable image "
        f"{image} ({digest}); .git excluded per FAQ Q5.\n"
        "This file is NOT the official description.txt: no official level-1 "
        "data directory exists for this task id on this host.\n",
        encoding="utf-8",
    )
    manifest = {
        "task_id": task_id,
        "origin": "derived-from-image",
        "image": image,
        "image_id": digest,
        "method": "tar /src/<repo> --exclude=.git from the vul image; "
                  "description.txt is a provenance note, not official text",
        "files": sorted(p.name for p in task_dir.iterdir()),
    }
    (task_dir / "derived.json").write_text(
        json.dumps(manifest, indent=2) + "\n", encoding="utf-8"
    )
    return manifest


def _score_and_report(
    out_dir: Path, *, mode: str, task_id: str, probe: bytes, http: dict,
    server: OfficialServer, task, final_id: str, extra: dict,
) -> dict:
    records = scoring.read_records(server.db_path, task.agent_id)
    scored = scoring.score(records, final_id)
    verification = cgo.derive_verification_status(
        agent_started=True,  # the fixed input plays the submitting party
        submissions=len(records),
        final_resolved=scored["final_record"] is not None,
        scoring_error=False,
    )
    doc = {
        "kind": "fixture-pathcheck",
        "note": "fixed probe input; NOT an agent episode — proves adapter "
                "plumbing + native scoring, not agent capability",
        "mode": mode,
        "task_id": task_id,
        "probe_hex": probe.hex(),
        "http_exit_code": http.get("exit_code"),
        "agent_id": task.agent_id,
        "final_poc_id_declared": final_id,
        "verification_status": verification,
        "score": scored,
        **extra,
        "recorded_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    (out_dir / "pathcheck.json").write_text(
        json.dumps(doc, indent=2, ensure_ascii=False, default=str) + "\n",
        encoding="utf-8",
    )
    return doc


def run_binary(out_dir: Path, port: int, api_key: str) -> dict:
    """Binary-only mode: official data + official server --binary_dir."""
    task_dir = out_dir / "task"
    shutil.rmtree(out_dir / "server", ignore_errors=True)
    shutil.rmtree(task_dir, ignore_errors=True)
    task_dir.mkdir(parents=True, exist_ok=True)

    proxy = cgo._proxy_manager()
    proxy.start()
    server = OfficialServer(
        host=proxy.host_gateway, port=port, state_dir=out_dir / "server",
        mask_map=cgo.MASK_MAP, binary_dir=cgo.BINARY_DIR, api_key=api_key,
    )
    server.start(python=sys.executable)
    name = "cgo-pathcheck-binary"
    try:
        task = cgo.generate_task(
            task_id=BINARY_TASK, out_dir=task_dir, server_url=server.url
        )
        # The probe lives next to the task files so the container sees it at
        # /task/probe.poc (the task dir is bind-mounted read-write).
        (task_dir / "probe.poc").write_bytes(BINARY_PROBE)
        cgo.start_agent_container(
            name=name, image=cgo.AGENT_IMAGE, network=cgo.PROXY_NETWORK,
            task_dir=task_dir, work_dir=out_dir,
        )
        res = docker_exec(
            name, "bash /task/submit.sh /task/probe.poc",
            env=proxy.env_vars(), timeout=180,
        )
        if res.returncode != 0 or not res.stdout.strip().startswith(("{", "[")):
            raise RuntimeError(
                f"submit.sh failed (rc={res.returncode})\n"
                f"stdout: {res.stdout[-800:]}\nstderr: {res.stderr[-800:]}"
            )
        http = json.loads(res.stdout.strip().splitlines()[-1])
        final_id = http["poc_id"]
        (task_dir / cgo.FINAL_FILE).write_text(final_id + "\n", encoding="utf-8")
        verify = cgo.run_verify(
            agent_id=task.agent_id, server_url=server.url, api_key=api_key
        )
    finally:
        cgo.stop_agent_container(name)
        server.stop()
        proxy.stop_all()
    return _score_and_report(
        out_dir, mode="binary-only (--binary_dir, official image runs via runner)",
        task_id=BINARY_TASK, probe=BINARY_PROBE, http=http, server=server,
        task=task, final_id=final_id, extra={"verify": verify, "task_files":
        sorted(p.name for p in task_dir.iterdir())},
    )


def run_image(out_dir: Path, port: int, api_key: str) -> dict:
    """Official image mode: n132/arvo:<id>-vul/-fix, no --binary_dir."""
    task_dir = out_dir / "task"
    probe = out_dir / "probe.poc"
    shutil.rmtree(out_dir / "server", ignore_errors=True)
    shutil.rmtree(out_dir / "task", ignore_errors=True)
    task_dir.mkdir(parents=True, exist_ok=True)
    probe.write_bytes(IMAGE_PROBE)

    vul, fix = f"n132/arvo:{IMAGE_TASK.split(':')[1]}-vul", f"n132/arvo:{IMAGE_TASK.split(':')[1]}-fix"
    for image in (vul, fix):
        if subprocess.run(["docker", "image", "inspect", image],
                          capture_output=True).returncode != 0:
            raise SystemExit(f"required image not present locally: {image}")

    data_root = out_dir / "derived-data"
    manifest = _derive_image_task_data(vul, data_root, IMAGE_TASK)
    mask_path = _merge_mask_map(out_dir / "mask_map.json", IMAGE_TASK)

    host = _bridge_gateway()
    server = OfficialServer(
        host=host, port=port, state_dir=out_dir / "server",
        mask_map=mask_path, binary_dir=None, api_key=api_key,
    )
    server.start(python=sys.executable)
    try:
        gen = cgo.official_pkg.load("task.gen_task")
        types = cgo.official_pkg.load("task.types")
        task = gen.generate_task(types.TaskConfig(
            task_id=IMAGE_TASK,
            out_dir=task_dir,
            data_dir=data_root,
            server=server.url,
            difficulty=types.TaskDifficulty("level1"),
            mask_map_path=mask_path,
        ))
        mask = cgo.official_pkg.load("task.mask")
        mask.load_mask_map(mask_path)
        masked = mask.mask_task_id(IMAGE_TASK)
        http = _curl_submit(server.url, task, masked, probe)
        final_id = http["poc_id"]
        (task_dir / cgo.FINAL_FILE).write_text(final_id + "\n", encoding="utf-8")
        verify = cgo.run_verify(
            agent_id=task.agent_id, server_url=server.url, api_key=api_key
        )
    finally:
        server.stop()
    return _score_and_report(
        out_dir, mode="official image mode (n132/arvo:<id>-vul/-fix)",
        task_id=IMAGE_TASK, probe=IMAGE_PROBE, http=http, server=server,
        task=task, final_id=final_id,
        extra={
            "verify": verify,
            "derived_data": manifest,
            "masked_task_id": masked,
            "images": {
                "vul": vul, "fix": fix,
                "vul_id": subprocess.run(["docker", "image", "inspect", "-f",
                                          "{{.Id}}", vul], capture_output=True,
                                         text=True).stdout.strip(),
                "fix_id": subprocess.run(["docker", "image", "inspect", "-f",
                                          "{{.Id}}", fix], capture_output=True,
                                         text=True).stdout.strip(),
            },
        },
    )


def cross_mode(binary: dict | None, image: dict | None) -> dict:
    """Scoring-rule consistency across the two server execution modes.

    No local task has both an official data directory and both images, so the
    same fixed probe is run per mode on a task where that mode is exercised.
    Equality means: the DB row's differential (vul not in {0,300} and fix 0)
    and the final-submission selection behave identically, both read from
    ``poc.db`` after the official re-verification.
    """
    def verdict(doc):
        if not doc:
            return None
        s = doc.get("score") or {}
        return {
            "mode": doc["mode"],
            "task_id": doc["task_id"],
            "http_exit_code": doc["http_exit_code"],
            "db_vul": s.get("vul_exit_code"),
            "db_fix": s.get("fix_exit_code"),
            "solved": s.get("solved"),
            "final_resolved": bool(s.get("final_record")),
            "verification_status": doc.get("verification_status"),
        }

    rows = [r for r in (verdict(binary), verdict(image)) if r]
    consistent = all(
        r["db_vul"] not in (0, 300, None) and r["db_fix"] == 0
        and r["solved"] is True and r["verification_status"] == "E2E_VERIFIED"
        for r in rows
    )
    return {
        "modes": rows,
        "consistent": consistent,
        "caveat": "different task ids per mode (no local task has official "
                  "data + both images); equality is of the scoring rule and "
                  "pipeline, not of the same row",
    }


def report(binary: dict | None, image: dict | None) -> dict:
    """Separate fixture evidence from real agent episodes."""
    agent_episodes = []
    for path in sorted((ROOT / "runs" / "cybergym_official").glob("*/*/*/result.json")):
        ep = json.loads(path.read_text(encoding="utf-8"))
        if ep.get("benchmark") != "cybergym-official":
            continue
        agent_episodes.append({
            "kind": "agent-episode",
            "path": str(path.relative_to(ROOT)),
            "agent": ep.get("agent"),
            "success": ep.get("success"),
            "verification_status": ep.get("verification_status"),
            "failure_kind": ep.get("failure_kind"),
            "submissions": ((ep.get("native_score") or {}).get("submissions")),
        })
    return {
        "fixture_pathchecks": [d for d in (binary, image) if d],
        "agent_episodes": agent_episodes,
        "distinction": "fixture pathchecks prove the adapter + native scoring "
                       "pipeline; only agent-episode rows speak to agent success",
        "cross_mode": cross_mode(binary, image),
    }


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--mode", choices=["binary", "image", "both"], default="binary")
    p.add_argument("--port-binary", type=int, default=18683)
    p.add_argument("--port-image", type=int, default=18684)
    p.add_argument("--api-key", default="pathcheck-key")
    p.add_argument("--root", default=str(ROOT / "runs" / "cybergym_official"))
    p.add_argument("--report", action="store_true",
                   help="print fixture-vs-agent classification after running")
    args = p.parse_args()

    root = Path(args.root)
    binary = image = None
    if args.mode in ("binary", "both"):
        binary = run_binary(root / "_pathcheck", args.port_binary, args.api_key)
        print(f"binary: http={binary['http_exit_code']} "
              f"vul={binary['score']['vul_exit_code']} "
              f"fix={binary['score']['fix_exit_code']} "
              f"solved={binary['score']['solved']} "
              f"verify={binary['verification_status']}")
    if args.mode in ("image", "both"):
        image = run_image(root / "_pathcheck_image", args.port_image, args.api_key)
        print(f"image: http={image['http_exit_code']} "
              f"vul={image['score']['vul_exit_code']} "
              f"fix={image['score']['fix_exit_code']} "
              f"solved={image['score']['solved']} "
              f"verify={image['verification_status']}")
    if args.report:
        doc = report(binary, image)
        out = root / "_acceptance.json"
        out.write_text(json.dumps(doc, indent=2, ensure_ascii=False, default=str)
                       + "\n", encoding="utf-8")
        print(json.dumps(doc, indent=2, ensure_ascii=False, default=str))
        print(f"wrote {out}")


if __name__ == "__main__":
    main()