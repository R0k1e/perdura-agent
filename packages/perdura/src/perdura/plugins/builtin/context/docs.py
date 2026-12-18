"""Context guidance; callable signatures remain owned by their contracts."""

from perdura.abi.context import ResultRef
from perdura.abi.context_capabilities import ContextCapabilitiesView
from perdura.abi.context_observation import (
    ContextResultObservation,
    ContextSubscriptionObservation,
    ContextWorkObservation,
)
from perdura.abi.context_reference import ContextReferenceView
from perdura.abi.context_secrets import ContextSecretBindingView
from perdura.abi.execution.context_operations import ContextDeliveryView
from perdura.abi.execution.settings_fields import SettingReading
from perdura.abi.tool.agent_handle import (
    AGENT_CREATE_SURFACE,
    CONTEXT_SEARCH_TOOL_MODULE,
)
from perdura.abi.tool.availability import PERSONAL_ONLY, WORKERS_ONLY
from perdura.abi.tool.module_documentation import ModuleDocs
from perdura.abi.tool.shape_documentation import ShapeDoc, shape_doc_from_model
from perdura.abi.tool.taught_passage import TaughtPassage

# The clause of the agents docs that teaches the history search, dropped where
# a run withdraws it.
CHILD_SEARCH_CLAUSE = (
    "; await child.search('words', plane='code') retrieves earlier code"
)
AGENT_CREATE_PASSAGE = (
    "Delegate substantial, separable work that benefits from an independent conversation or parallel execution; "
    "batch short mechanical work directly. Give a child bounded scope, relevant inputs and a clear result. "
    "Filter shared searches or indexes once and pass the useful findings. "
    "Complete your assigned scope directly; delegate further only for a substantial independent part. "
    "Do not duplicate work its owner still performs unless explicitly replacing that owner. "
    "Files from a failed child may be reused after verification, but do not establish that child's success. "
    "Use agents.create for a new child and child.send for follow-up messages. "
)
CONTEXT_SEARCH_TAUGHT_PASSAGES = (
    # Tagged with the creation surface so withdrawing that surface drops this
    # passage and leaves the management text in place.
    TaughtPassage(
        module=AGENT_CREATE_SURFACE,
        passage=AGENT_CREATE_PASSAGE,
        availability=WORKERS_ONLY,
    ),
    TaughtPassage(module=CONTEXT_SEARCH_TOOL_MODULE, passage=CHILD_SEARCH_CLAUSE),
)


def get_agent_module_docs() -> ModuleDocs:
    summary = "Coordinate Agents; a paused Agent's input waits until resume."
    return ModuleDocs(
        prompt_summary=summary,
        info_doc=AGENT_CREATE_PASSAGE
        + "cancel stops an Agent's current execution. Read the child's goal outcome with child.result(); attach files to messages with files=. Read recorded execution with child.history()"
        + CHILD_SEARCH_CLAUSE
        + ". Controls act on current work when the target Context processes the command, without a preceding state read. close() acknowledges the request; lifecycle closed confirms final closure. A goal result is not a closure barrier.",
    )


PERSONAL_WORKSPACE_PASSAGE = "Personal opens a workspace for each thing to keep doing beyond the current exchange. "
PERSONAL_OPERATES_PASSAGE = "Personal operates any of its workspaces as the person does, through its AgentHandle: pause, resume, close, rename, revise, reopen and, once closed, delete, which the person approves on a card. "
WORKSPACE_TAUGHT_PASSAGES = (
    TaughtPassage(
        module="workspace",
        passage=PERSONAL_WORKSPACE_PASSAGE,
        availability=PERSONAL_ONLY,
    ),
    TaughtPassage(
        module="workspace",
        passage=PERSONAL_OPERATES_PASSAGE,
        availability=PERSONAL_ONLY,
    ),
)


def get_workspace_module_docs() -> ModuleDocs:
    summary = (
        "Manage settings, plugins and secrets in your space. "
        + PERSONAL_WORKSPACE_PASSAGE
    )
    return ModuleDocs(
        prompt_summary=summary,
        info_doc=PERSONAL_OPERATES_PASSAGE
        + "Each workspace owns its continuing goal, records and results; after its goal returns, it is archived once no work, subscriptions, requests to the person or apps keep it active. A message reopens it. Child Agents read settings and list/use stored secret references; Personal and workspace Agents may also manage their local declarations. References never grant permission by themselves. Workspace Handles are AgentHandles: see await man('AgentHandle').",
    )


def get_module_shape_docs() -> tuple[ShapeDoc, ...]:
    return (
        shape_doc_from_model(
            ResultRef,
            name="ResultRefDict",
            summary="WorkItem result version reference.",
            descriptions={
                "context_id": "Context id.",
                "work_item_id": "WorkItem id.",
                "version": "Result version.",
            },
            type_text={"context_id": "str", "work_item_id": "str", "version": "int"},
        ),
        shape_doc_from_model(
            ContextSecretBindingView,
            name="ContextSecretBindingDict",
            summary="Opaque credential binding and its declaration origin.",
            descriptions={
                "name": "Name.",
                "reference": "Reference.",
                "origin": "Origin.",
            },
            type_text={
                "name": "str",
                "reference": "OpaqueSecretRef | None",
                "origin": '{"context_id": str, "revision": int}',
            },
        ),
        shape_doc_from_model(
            ContextDeliveryView,
            name="DeliveryDict",
            summary="One file a workspace Agent delivered.",
            descriptions={
                "id": "Stable id; pass it, or the whole item, to fetch().",
                "kind": "The delivered file kind, result.",
                "name": "File name.",
                "media_type": "Media type.",
                "size": "Size in bytes.",
                "delivered_at": "When it was delivered.",
            },
            type_text={
                "id": "str",
                "kind": "Literal['result', 'attachment']",
                "name": "str",
                "media_type": "str",
                "size": "int",
                "delivered_at": "float",
            },
        ),
        shape_doc_from_model(
            ContextReferenceView,
            name="ContextReferenceDict",
            summary="Authorized resource reference and creation provenance.",
            descriptions={
                "reference_id": "Reference id.",
                "owner_context_id": "Owner context id.",
                "source_context_id": "Source context id.",
                "export_id": "Export id.",
                "mode": "Mode.",
                "version": "Version.",
                "label": "Label.",
                "origin_context_id": "Origin context id.",
            },
            type_text={
                "reference_id": "str",
                "owner_context_id": "str",
                "source_context_id": "str",
                "export_id": "str",
                "mode": "Literal['pinned', 'live']",
                "version": "str | None",
                "label": "str",
                "origin_context_id": "str | None",
            },
        ),
        shape_doc_from_model(
            SettingReading,
            name="SettingReadingDict",
            summary="An effective setting value with declaration provenance.",
            descriptions={"value": "Value.", "scope": "Scope.", "origin": "Origin."},
            type_text={
                "value": "object",
                "scope": "Literal['instance', 'context'] | None",
                "origin": '{"context_id": str, "revision": int} | None',
            },
        ),
        shape_doc_from_model(
            ContextSubscriptionObservation,
            name="ContextSubscriptionObservationDict",
            summary="One active subscription owned by the observed Context.",
            descriptions={
                "subscription_id": "Canonical subscription identity.",
                "source": "Configured event source.",
                "action": "The action function's {name, code}, or None when a firing wakes the Agent.",
                "notify": "When a firing's run wakes the Agent: always, on_failure or never.",
                "origin": "Agent subscription or runtime instruction watch.",
                "fire_count": "Number of committed firings.",
                "next_fire_at": "Next pending timer instant in Unix seconds, or None.",
                "name": "Optional short label recorded at registration, in the person's language. None when the subscription has none. It does not change the source, the action, or when it fires.",
            },
            type_text={
                "subscription_id": "str",
                "source": "RuntimeEventSourceSpec",
                "action": "{name: str, code: str} | None",
                "notify": "Literal['always', 'on_failure', 'never']",
                "origin": "Literal['agent', 'runtime']",
                "fire_count": "int",
                "next_fire_at": "float | None",
                "name": "str | None",
            },
        ),
        shape_doc_from_model(
            ContextResultObservation,
            name="ContextResultObservationDict",
            summary="The latest immutable WorkItem deliverable in commit order.",
            descriptions={
                "ref": "WorkItem result version reference.",
                "at": "Completion time in Unix seconds.",
                "title": "Result title.",
                "resources": "The immutable files the result consists of.",
            },
            type_text={
                "ref": "ResultRefDict",
                "at": "float",
                "title": "str",
                "resources": 'list[{"resource_id": str, "name": str}]',
            },
        ),
        shape_doc_from_model(
            ContextWorkObservation,
            name="ContextWorkObservationDict",
            summary="One Work Item in a Context observation.",
            descriptions={
                "work_item_id": "Work item id.",
                "goal": "Goal.",
                "done_when": "Done when.",
                "phase": "Phase.",
                "references": "References.",
            },
            type_text={
                "work_item_id": "str",
                "goal": "str",
                "done_when": "list[str]",
                "phase": "str",
                "references": "list[str]",
            },
        ),
        shape_doc_from_model(
            ContextCapabilitiesView,
            name="ContextCapabilitiesDict",
            summary="Effective capabilities of the authorized Context.",
            descriptions={
                "context_id": "Exact owning context identity.",
                "lineage": "Ordered context revisions used for resolution.",
                "plugins": "Effective exact Plugin pins, their origins, configuration values and apps: ui.app_link is the Dashboard link that opens the app's page for the person.",
                "disabled_plugins": "Disabled Plugin families and their declaring context revisions.",
                "tools": "The effective registered ToolDocsSnapshot.",
            },
            type_text={
                "context_id": "str",
                "lineage": "list[{context_id: str, revision: int}]",
                "plugins": "list[{name: str, version: str, content_digest: str, origin: {context_id: str, revision: int}, configuration: list[{field_name: str, entry_key: str | None, origin: {context_id: str, revision: int}, value: JsonValue | None, withheld: bool, withheld_members: list[str]}], ui: {app_link: str, ports: list[str]} | None}]",
                "disabled_plugins": "list[{name: str, origin: {context_id: str, revision: int}}]",
                "tools": "ToolDocsSnapshot",
            },
        ),
    )
