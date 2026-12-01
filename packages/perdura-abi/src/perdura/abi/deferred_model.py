"""Boundary models whose first schema construction has one process owner."""

from __future__ import annotations

import threading
from collections.abc import Mapping

from pydantic import BaseModel, ConfigDict

_SCHEMA_CONSTRUCTION = threading.RLock()


class DeferredBoundaryModel(BaseModel):
    """Serialize automatic first-use rebuilds, including nested model schemas.

    A failed rebuild publishes no completed model; a later validation retries
    through the same owner. Completed validators require no lock to validate.
    """

    model_config = ConfigDict(defer_build=True)

    @classmethod
    def model_rebuild(
        cls,
        *,
        force: bool = False,
        raise_errors: bool = True,
        _parent_namespace_depth: int = 2,
        _types_namespace: Mapping[str, object] | None = None,
    ) -> bool | None:
        with _SCHEMA_CONSTRUCTION:
            return super().model_rebuild(
                force=force,
                raise_errors=raise_errors,
                _parent_namespace_depth=_parent_namespace_depth + 1,
                _types_namespace=_types_namespace,
            )
