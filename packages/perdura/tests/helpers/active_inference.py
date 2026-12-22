"""Native Inference admission through HTTP and the Context Actor."""

from perdura.kernel.context.code_run_state import InferenceAdmission
from perdura.primitive.identities import ContextId, OperationId

from helpers.active_code_run import create_native_context
from helpers.native_external_runs import NativeExternalRuns


async def admit_active_inference(
    opened: NativeExternalRuns, *, key: str = "active-inference-source"
) -> tuple[ContextId, InferenceAdmission]:
    """Admit the Inference that answers a new Context's opening, as the Host does.

    No model runs: the admission stays the Context's active Inference until a
    test settles or controls it.
    """

    context_id = await create_native_context(opened, key=key)
    await opened.conversation.dispatch_pending_context_conversation(context_id)
    state = await opened.contexts.snapshot(context_id)
    admission = state.code_runs.active_inference()
    if admission is None:
        raise AssertionError("The Context opening admitted no Inference")
    return context_id, admission


async def admit_queued_inference(
    opened: NativeExternalRuns, *, key: str = "active-inference-source"
) -> tuple[ContextId, OperationId]:
    """The admitted Inference's identity, for tests that address it only."""

    context_id, admission = await admit_active_inference(opened, key=key)
    return context_id, admission.origin.operation_id
