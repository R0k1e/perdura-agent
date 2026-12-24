"""Read canonical Dashboard Inference query addresses and old bookmarks."""

from typing import Annotated

from fastapi import Depends, HTTPException, Query
from perdura.primitive.identities import InferenceAddress


def _inference_query_address(
    inference_id: InferenceAddress | None = None,
    legacy_run_id: Annotated[
        str | None, Query(alias="run_id", include_in_schema=False)
    ] = None,
) -> InferenceAddress | None:
    if (
        inference_id is not None
        and legacy_run_id is not None
        and inference_id != legacy_run_id
    ):
        raise HTTPException(
            status_code=422,
            detail={
                "code": "validation_error",
                "message": "Conflicting Inference addresses",
            },
        )
    if inference_id is not None:
        return inference_id
    return None if legacy_run_id is None else InferenceAddress(legacy_run_id)


InferenceQueryAddress = Annotated[
    InferenceAddress | None, Depends(_inference_query_address)
]
