"""Work module documentation."""

from perdura.abi.tool.module_documentation import ModuleDocs
from perdura.abi.tool.projection_shape import handle_state_shape
from perdura.abi.tool.shape_documentation import ShapeDoc, shape_doc_from_model
from perdura.plugins.builtin.work.tools.work_handle import WorkItemHandle
from perdura.plugins.builtin.work.tools.work_item_state import (
    WorkItemTerminalSubscriptions,
)


def get_module_docs() -> ModuleDocs:
    """Return work submodule prose with lifecycle guidance visible every Step."""
    prompt_summary = (
        "Track a subtask or continuing commitment within this Context's goal as a WorkItem across waits "
        "or executions, or when it needs independent acceptance; record it early. "
        "A distinct outcome you take on for the person has its own WorkItem, including "
        "short requests. An internal chain of calls may be carried by that item. "
        "State the current stage and the remaining work, "
        "an actual wait or deadline, and the evidence "
        "each commitment rests on. Update a commitment "
        "when one of those facts materially changes. Do not record every Step or "
        "micro-action, and do not invent a later stage, an ETA, or a percentage. "
        "Start each WorkItem before "
        "its work. Ordinary progress stays here and does not need a Channel message. "
        "Deleting the last name of an open WorkItem cancels it."
    )
    info_doc = "WorkItems are the open-work ledger: keep business data in files or variables. Act through the WorkItem Handle you hold. You may start and complete a new item in its creation Step.\nLifecycle:\n  ready => active: item.start()\n  completed => active: item.start()\n  active => completed: item.complete(files=[...])\n  ready or active => cancelled: item.cancel()\n  ready or active => same phase: item.update(...)\n  active => active with a registered wait: item.wait(...)\n  active with a registered wait => active: settlement or item.withdraw()\nCompleting an item or goal does not cancel event subscriptions; review active_subscriptions returned by complete/cancel and unsubscribe those no longer needed."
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
            "active_subscriptions": "Readable subscription lines with source, fire count and next scheduled fire; completing this item does not cancel them.",
        },
        type_text={"active_subscriptions": "list[str]"},
    )
    return (
        terminal.model_copy(
            update={"extends": state.name, "handle_state_of": state.handle_state_of}
        ),
    )
