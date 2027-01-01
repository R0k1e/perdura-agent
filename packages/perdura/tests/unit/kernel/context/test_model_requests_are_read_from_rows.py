"""Usage counts every model request that the rows of a Context hold."""

from pathlib import Path

from helpers.context_store import open_context_store
from helpers.lived_context import open_lived_context
from perdura.abi.execution.run_name import RunNameSource
from perdura.abi.plugin.provider_usage import UsageMetrics
from perdura.kernel.context.code_run_state import (
    InferenceTurnRecord,
    inference_public_id,
)
from perdura.kernel.context.request_rows import recorded_requests
from perdura.kernel.run.name_record import RunNameRecord
from perdura.primitive.identities import (
    InferenceAddress,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
)


async def test_a_released_run_is_found_by_both_ids_with_what_naming_it_cost(
    tmp_path: Path,
) -> None:
    context = await open_lived_context(tmp_path / "answered.db")
    answered = await context.answers(await context.hears("Name this"))
    await context.close()

    naming = RunNameRecord(
        name="Recorded",
        source=RunNameSource.AUTO,
        model_id="naming-model",
        usage=UsageMetrics(input_tokens=7, output_tokens=3),
    )
    # The rows a released Run becomes: its old id beside the Inference's own,
    # and the recorded name for the Runs that were named.
    admissions = tuple(
        answered.model_copy(
            update={
                "origin": answered.origin.model_copy(
                    update={
                        "operation_id": OperationId(f"inference-{number}"),
                        "run_id": RunId(f"run-{number}"),
                    }
                ),
                "name": naming if number == 0 else None,
            }
        )
        for number in range(3)
    )
    turns = tuple(
        InferenceTurnRecord(
            seq=seq,
            message_id=MessageId(f"turn-{seq}"),
            run_id=RunId(f"run-{number}"),
            inference_id=OperationId(f"inference-{number}"),
            turn=seq,
            completed_at=OccurredAt(2.0 + seq),
            finish_reason="stop",
            usages=(UsageMetrics(input_tokens=seq + 1),),
        )
        # The last Run never settled a request, so it has none to count.
        for seq, number in enumerate((0, 0, 1))
    )
    store = await open_context_store(tmp_path / "context.db", *admissions, *turns)
    try:
        assert len(await store.read(recorded_requests)) == len(turns) + 1
        for admission, settled in zip(admissions, (2, 1, 0), strict=True):
            address = inference_public_id(admission.origin)
            own = InferenceAddress(str(admission.origin.operation_id))
            by_run, by_inference = [
                await store.read(
                    lambda rows, asked=asked: recorded_requests(rows, asked)
                )
                for asked in (address, own)
            ]
            assert by_run == by_inference
            assert {request.inference_id for request in by_run} <= {address}
            assert len(by_run) == settled + (admission.name is not None)
            if admission.name is not None:
                (call,) = by_run[-1].calls
                assert call.model_id == admission.name.model_id
                assert call.usage == admission.name.usage
    finally:
        await store.log.close()
