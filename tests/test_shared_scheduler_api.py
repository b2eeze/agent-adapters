"""The shared-image scheduler must only call functions run_matrix actually has.

A renamed helper (``_prune_task_images`` -> ``_prune_images_for_task``) crashed
the 8-worker campaign the first time a task finished, hours after start-up,
because the mismatch only surfaces on the completion path.
"""
from __future__ import annotations

import re
from pathlib import Path

from scripts import run_matrix as rm

SHARED = Path(__file__).resolve().parents[1] / "scripts" / "run_eb_shared_1214.py"


def test_every_run_matrix_attribute_used_by_the_shared_scheduler_exists():
    src = SHARED.read_text(encoding="utf-8")
    names = sorted(set(re.findall(r"\brm\.(\w+)", src)))
    assert names, "expected the scheduler to reuse run_matrix helpers"
    missing = [n for n in names if not hasattr(rm, n)]
    assert not missing, f"run_eb_shared_1214.py calls missing helpers: {missing}"