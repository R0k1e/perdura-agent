"""Usage counts every model request that the rows of a Context hold."""

from pathlib import Path

from helpers.context_store import open_context_store
from helpers.long_context_history import personal_run_naming_history
from helpers.upgraded_history import upgraded
from perdura.kernel.context.code_run_state import inference_public_id
from perdura.kernel.context.request_rows import recorded_requests
from perdura.primitive.identities import InferenceAddress


async def test_a_released_run_is_found_by_both_ids_with_what_naming_it_cost(
    tmp_path: Path,
) -> None:
    code_runs = upgraded(personal_run_naming_history(runs=4)).state.code_runs
    store = await open_context_store(
        tmp_path / "context.db", *code_runs.admissions, *code_runs.turns
    )
    try:
        everything = await store.read(recorded_requests)
        named = [item for item in code_runs.admissions if item.name is not None]
        assert named
        assert len(everything) == len(code_runs.turns) + len(named)

        for admission in code_runs.admissions:
            address = inference_public_id(admission.origin)
            own = InferenceAddress(str(admission.origin.operation_id))
            by_run, by_inference = [
                await store.read(
                    lambda rows, asked=asked: recorded_requests(rows, asked)
                )
                for asked in (address, own)
            ]
            assert by_run == by_inference
            # A Run whose last request never settled has none to count.
            assert {request.inference_id for request in by_run} <= {address}
            turns = [
                turn
                for turn in code_runs.turns
                if turn.inference_id == admission.origin.operation_id
            ]
            assert len(by_run) == len(turns) + (admission.name is not None)
            if admission.name is not None:
                (call,) = by_run[-1].calls
                assert call.model_id == admission.name.model_id
                assert call.usage == admission.name.usage
    finally:
        await store.log.close()
