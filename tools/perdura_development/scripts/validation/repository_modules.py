"""The one loader of repository files that are not on the import path.

A file is loaded once per process and registered under its file stem, the
name a plain `import` of it uses, so a script that imports it normally and a
script that loads it by path hold one module object, and one class for each of
its exceptions. Its own directory is importable while and after it loads, as
when it runs as a script, so its sibling imports resolve. A leaf: it imports
only the standard library.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType

REPOSITORY_ROOT = Path(__file__).resolve().parents[4]


def repository_module(relative_path: str) -> ModuleType:
    """The module defined by the repository file at `relative_path`."""
    path = (REPOSITORY_ROOT / relative_path).resolve()
    name = path.stem
    loaded = sys.modules.get(name)
    if loaded is not None:
        loaded_file = getattr(loaded, "__file__", None)
        if loaded_file is None or Path(loaded_file).resolve() != path:
            raise ImportError(
                f"[repository_modules] {name} is already loaded from "
                f"{loaded_file}, not {path}"
            )
        return loaded
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"[repository_modules] cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    if str(path.parent) not in sys.path:
        sys.path.append(str(path.parent))
    sys.modules[name] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        del sys.modules[name]
        raise
    return module
