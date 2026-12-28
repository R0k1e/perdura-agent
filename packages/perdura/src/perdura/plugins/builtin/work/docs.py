"""Work module documentation."""

from perdura.abi.tool.module_documentation import ModuleDocs
from perdura.abi.tool.projection_shape import handle_state_shape
from perdura.abi.tool.shape_documentation import ShapeDoc, shape_doc_from_model
from perdura.plugins.builtin.work.tools.work_handle import WorkItemHandle
from perdura.plugins.builtin.work.tools.work_item_state import (
    WorkItemTerminalSubscriptions,
)


def get_module_docs() -> ModuleDocs:
    """Return the work module's summary and its man page prose."""
    prompt_summary = (
        "A WorkItem records work that spans waits, delegation or several CodeRuns, "
        "or that someone follows: `item = await work.create(goal)` starts it and "
        "`await item.complete(...)` or `await item.cancel(...)` settles it. "
        "Deleting the last name of an open WorkItem cancels it. "
        "When a person writes while items are open, update or cancel the items the "
        "message changes, and tell that person which work you dropped."
    )
    info_doc = (
        "A WorkItem is active from creation and settles with complete(...) or "
        "cancel(...); reopen() reopens a completed one, and a cancelled one stays "
        "ended. update(...) changes an open item. Completing ends no event "
        "subscription: complete and cancel return the active_subscriptions still "
        "running."
    )
    return ModuleDocs(
        prompt_summary=prompt_summary,
        info_doc=info_doc,
    )


def get_module_shape_docs() -> tuple[ShapeDoc, ...]:
    state = handle_state_shape(WorkItemHandle.contract)
    if state is None:
        raise ValueError("WorkItemHandle must declare its state shape")
    terminal = shape_doc_from_model(
        WorkItemTerminalSubscriptions,
        name="WorkItemTerminalResultDict",
        summary="The item after completion or cancellation, and current active Agent subscriptions.",
        descriptions={
            "still_open": "Only on completion with an open wait. Its kind and target_id name the outstanding dependency.",
            "active_subscriptions": "Readable subscription lines with source, fire count and next scheduled fire; completing this item does not cancel them.",
        },
        type_text={"active_subscriptions": "list[str]", "still_open": "dict[str, str]"},
    )
    return (
        terminal.model_copy(
            update={"extends": state.name, "handle_state_of": state.handle_state_of}
        ),
    )
