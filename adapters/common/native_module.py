"""Load a native benchmark runner by path under a unique module name.

All three benchmarks ship a top-level ``run_agent`` module (and Hermes installs
one into site-packages as well). A plain ``import run_agent`` resolves through
``sys.modules``, so in a single process the first import wins and the second
benchmark silently patches the *wrong* runner — e.g. ExploitGym's
``build_agent_spec`` lookup hits CyberGym's module and raises AttributeError.

Loading by absolute path under a benchmark-specific name keeps each native
runner isolated, which is what a batch entry point needs. The module object is
still registered in ``sys.modules`` (under its unique name) so dataclasses,
pickling and ``multiprocessing`` behave normally.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType


def load_native_module(name: str, path: str | Path) -> ModuleType:
    """Import ``path`` as ``name``, reusing the already-loaded module if present."""
    cached = sys.modules.get(name)
    if cached is not None:
        return cached
    path = Path(path)
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load native module from {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        sys.modules.pop(name, None)
        raise
    return module