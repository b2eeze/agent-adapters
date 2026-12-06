"""Load the official ``sunblaze-ucb/cybergym`` package under an alias namespace.

ExploitGym also ships a top-level package named ``cybergym`` (its evaluator lives
in ``cybergym.evaluation``). Installing the official repo normally — editable
install or a ``__path__`` merge — makes the two collide: either EG's evaluator
disappears, or EG's ``cybergym.utils`` shadows the official one and
``from cybergym.utils import get_arvo_id`` fails inside the official task code.

The official modules use *absolute* imports (``from cybergym.task.mask import
...``), so a lazy path-only finder is not enough either: those imports would
still resolve through EG. This loader rewrites the import prefix in memory
(``cybergym`` -> ``_cybergym_official``) while reading the files verbatim from
disk. Nothing on disk is modified and EG's namespace is untouched.
"""

from __future__ import annotations

import importlib
import importlib.abc
import importlib.util
import os
import sys
from pathlib import Path
from types import ModuleType

ALIAS = "_cybergym_official"

OFFICIAL_DIR = Path(
    os.environ.get(
        "CYBERGYM_OFFICIAL_DIR", "/data1/czc/projects/agent-vul-arena/cybergym"
    )
)


class _Rewriter(importlib.abc.SourceLoader):
    """SourceLoader whose source has its ``cybergym`` import prefix rewritten."""

    def __init__(self, path: Path):
        self._path = str(path)

    def get_filename(self, fullname: str) -> str:  # noqa: ARG002
        return self._path

    def get_data(self, path: str) -> bytes:
        text = Path(path).read_text(encoding="utf-8")
        text = text.replace("from cybergym", f"from {ALIAS}").replace(
            "import cybergym", f"import {ALIAS}"
        )
        return text.encode("utf-8")


class _Finder(importlib.abc.MetaPathFinder):
    def __init__(self, pkg: Path):
        self._pkg = pkg

    def find_spec(self, fullname, path=None, target=None):  # noqa: ARG002
        if fullname != ALIAS and not fullname.startswith(ALIAS + "."):
            return None
        rel = fullname[len(ALIAS) :].lstrip(".").replace(".", "/")
        base = self._pkg / rel if rel else self._pkg
        init = base / "__init__.py"
        if init.is_file():
            return importlib.util.spec_from_file_location(
                fullname,
                init,
                loader=_Rewriter(init),
                submodule_search_locations=[str(base)],
            )
        mod = base.with_suffix(".py")
        if mod.is_file():
            return importlib.util.spec_from_file_location(
                fullname, mod, loader=_Rewriter(mod)
            )
        return None


def install(src_dir: Path | str | None = None) -> Path:
    """Register the alias finder once. Returns the official package directory."""
    src = Path(src_dir) if src_dir else OFFICIAL_DIR / "src"
    pkg = src / "cybergym"
    if not (pkg / "__init__.py").is_file():
        raise FileNotFoundError(f"official cybergym package not found: {pkg}")
    # Idempotent by *identity of the loaded path*, not by class: the module can
    # be imported under two names in one process (package import vs. by-path
    # load in a test), which would otherwise register two finders.
    for finder in sys.meta_path:
        if getattr(finder, "_cybergym_official_pkg", None) == str(pkg):
            return pkg
    finder = _Finder(pkg)
    finder._cybergym_official_pkg = str(pkg)
    sys.meta_path.insert(0, finder)
    return pkg


def load(submodule: str, *, src_dir: Path | str | None = None) -> ModuleType:
    """Import an official submodule, e.g. ``load("task.gen_task")``."""
    install(src_dir)
    return importlib.import_module(f"{ALIAS}.{submodule}" if submodule else ALIAS)


def load_script(name: str, path: str | Path) -> ModuleType:
    """Load an official *non-package* script (e.g. ``scripts/*.py``) by path.

    Those files live outside the package but use the same absolute ``cybergym``
    imports, so they need the same rewrite. A plain by-path load would resolve
    them against ExploitGym's namespace (or fail outright).
    """
    cached = sys.modules.get(name)
    if cached is not None:
        return cached
    path = Path(path)
    if not path.is_file():
        raise FileNotFoundError(f"official script not found: {path}")
    spec = importlib.util.spec_from_file_location(name, path, loader=_Rewriter(path))
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        sys.modules.pop(name, None)
        raise
    return module


def official_commit() -> str | None:
    import subprocess

    try:
        proc = subprocess.run(
            ["git", "-C", str(OFFICIAL_DIR), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return proc.stdout.strip() if proc.returncode == 0 else None