"""Load Perdura's one shared Hatch build hook for this package.

The hook's single source is ``packages/perdura/hatch_build.py``. A checkout
loads it from there; this package's source distribution carries a copy as
``perdura_hatch_build.py`` beside this file, so a wheel rebuilds from the
extracted sdist without the checkout.
"""

from __future__ import annotations

from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path

from hatchling.builders.hooks.plugin.interface import BuildHookInterface

_ARCHIVED = "perdura_hatch_build.py"
_CHECKOUT = Path("packages/perdura/hatch_build.py")


def _shared_hook_path() -> Path:
    here = Path(__file__).resolve().parent
    archived = here / _ARCHIVED
    if archived.is_file():
        return archived
    for root in here.parents:
        if (root / _CHECKOUT).is_file():
            return root / _CHECKOUT
    raise FileNotFoundError(
        f"[{Path(__file__).name}] location={here}; cause=the shared Perdura "
        f"build hook is missing; expected={_ARCHIVED} beside this file or "
        f"{_CHECKOUT} in an enclosing checkout"
    )


def get_build_hook() -> type[BuildHookInterface]:
    path = _shared_hook_path()
    spec = spec_from_file_location("perdura_hatch_build", path)
    if spec is None or spec.loader is None:
        raise ImportError(f"[hatch_build.py] cannot load the shared hook at {path}")
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.ForcedIncludeGuardBuildHook
