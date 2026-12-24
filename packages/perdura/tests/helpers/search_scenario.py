"""One workspace, its child, Personal and their files, as Dashboard search reads them."""

from dataclasses import dataclass, field
from pathlib import Path
from typing import cast

from perdura.abi.execution.filesystem_identity import FilesystemNamespace
from perdura.abi.plugin.endpoint import context_endpoint_id, dashboard_endpoint_id
from perdura.abi.resource_attachment import (
    ResourceLocation,
    ResourceLocationRoot,
    SubmittedResource,
)
from perdura.abi.result_reference import PublicationFile, ResultVersionRef
from perdura.abi.tool.availability import AgentRole
from perdura.app.application_boundary import BoundaryCallContext
from perdura.app.context_actor_access import ContextRuntimeUnavailableError
from perdura.app.dashboard_search import DashboardSearchUseCases
from perdura.app.dashboard_search_sources import DashboardSearchSources
from perdura.app.file_use_cases import FileRuntime, FileUseCases
from perdura.app.receipt_work_history import ReceiptWorkHistory, ReceiptWorkItemHistory
from perdura.infra.persistence.fs.backend_files import LocalBackendFileAccess
from perdura.kernel.communication.context_opening import (
    operator_channel_id,
    parent_context_channel_id,
)
from perdura.kernel.communication.models import (
    MessageContentKind,
    PostedCommunicationMessage,
    TextMessageContent,
)
from perdura.kernel.context.filesystem import ContextFilesystemRoots
from perdura.kernel.context.models import ContextDeclarations, ContextRecord
from perdura.kernel.context.resolution import (
    ContextLineage,
    ResolvedContext,
    resolve_context,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.context.work.publications import PublishedResult, ResultStore
from perdura.kernel.context.work.records import WorkItemRecord, WorkPhase, WorkState
from perdura.kernel.instance.context_provisioning import (
    ContextDirectory,
    ContextDirectoryEntry,
    ContextProvisioningIntent,
    ContextProvisioningPhase,
)
from perdura.primitive.identities import (
    ChannelId,
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
    ResourceId,
    RunId,
    WorkItemId,
)

from helpers.communication_state import (
    channel_with_members,
    context_endpoint,
    merge_communication_states,
    operator_channel_state,
    with_messages,
)
from helpers.context_execution import responsible_descriptor
from helpers.dated_receipt_history import dated_workspace
from helpers.long_context_history import long_context
from helpers.upgraded_history import upgraded_state

PERSONAL = ContextId("search-personal")
WORKSPACE = ContextId("search-workspace")
CHILD = ContextId("search-child")
QUERY = "hacker news"
DELIVERED = MessageId("delivered-app")


def _message(
    context_id: ContextId,
    message_id: str,
    text: str,
    at: float,
    *,
    channel_id: ChannelId | None = None,
    from_person: bool,
    sender: ContextId | None = None,
) -> PostedCommunicationMessage:
    return PostedCommunicationMessage(
        message_id=MessageId(message_id),
        channel_id=channel_id or operator_channel_id(context_id),
        sender_endpoint_id=dashboard_endpoint_id(context_id)
        if from_person
        else context_endpoint_id(sender or context_id),
        content=TextMessageContent(kind=MessageContentKind.TEXT, text=text),
        attachments=(),
        reply_to=None,
        occurred_at=OccurredAt(at),
        origin=None,
    )


def _item(context_id: ContextId, item_id: str, goal: str, phase: WorkPhase):
    return WorkItemRecord(
        work_item_id=WorkItemId(item_id),
        context_id=context_id,
        goal=goal,
        phase=phase,
    )


@dataclass
class SearchScenario:
    states: dict[ContextId, ContextState]
    receipts: dict[ContextId, ReceiptWorkHistory]
    roots: dict[ContextId, ContextFilesystemRoots]
    instance_dir: Path
    snapshot_reads: int = 0
    # Contexts whose owner cannot serve, each with the refusal a read meets.
    unavailable: dict[ContextId, ContextRuntimeUnavailableError] = field(
        default_factory=dict
    )

    async def directory(self, call: BoundaryCallContext) -> ContextDirectory:
        return ContextDirectory(
            personal_context_id=PERSONAL,
            entries=tuple(
                ContextDirectoryEntry(
                    intent=ContextProvisioningIntent(
                        context_id=owner,
                        parent_context_id=state.record.parent_context_id,
                        layer=state.record.layer,
                        operation_id=OperationId(owner),
                        instructions=state.record.instructions,
                        initial_responsible=responsible_descriptor(owner),
                        initial_declarations=ContextDeclarations(),
                        parent_endpoint=None
                        if state.record.parent_context_id is None
                        else responsible_descriptor(state.record.parent_context_id),
                    ),
                    phase=ContextProvisioningPhase.READY,
                    provisioning_message_id=MessageId(f"provision-{owner}"),
                    opened_message_id=MessageId(f"open-{owner}"),
                )
                for owner, state in self.states.items()
            ),
        )

    async def current(
        self, call: BoundaryCallContext, context_id: ContextId
    ) -> ContextState:
        refusal = self.unavailable.get(context_id)
        if refusal is not None:
            raise refusal
        return self.states[context_id].current_view()

    async def stored_title(
        self, call: BoundaryCallContext, context_id: ContextId
    ) -> str | None:
        return self.states[context_id].record.title

    async def snapshot(
        self, call: BoundaryCallContext, context_id: ContextId
    ) -> ContextState:
        self.snapshot_reads += 1
        return self.states[context_id]

    async def read_receipt_work(
        self, call: BoundaryCallContext, state: ContextState
    ) -> ReceiptWorkHistory | None:
        return self.receipts.get(state.record.context_id, ReceiptWorkHistory())

    async def configuration_for(
        self, state: ContextState, run_id: RunId | None = None
    ) -> ResolvedContext:
        nodes = [state.record]
        while nodes[0].parent_context_id is not None:
            nodes.insert(0, self.states[nodes[0].parent_context_id].record)
        return resolve_context(ContextLineage(nodes=tuple(nodes)))

    def filesystem_roots(
        self, context_id: ContextId, run_id: RunId | None = None
    ) -> ContextFilesystemRoots:
        return self.roots[context_id]

    def search(self) -> DashboardSearchUseCases:
        files = FileUseCases(
            runtime=cast(FileRuntime, self),
            clock=lambda: OccurredAt(10_000),
            backend_files=LocalBackendFileAccess(instance_dir=self.instance_dir),
        )
        return DashboardSearchUseCases(DashboardSearchSources(self, files=files))


def search_scenario(root: Path) -> SearchScenario:
    """Personal, a Hacker News workspace with four Runs, and a child Agent.

    The workspace and its child share one workspace directory; Personal's
    delegation reaches the workspace on their Agent-to-Agent Channel.
    """

    personal_dir = root / "personal"
    workspace_dir = root / "workspace"
    for directory in (
        personal_dir,
        workspace_dir / "app",
        *(root / f"agent-{name}" for name in ("personal", "workspace", "child")),
    ):
        directory.mkdir(parents=True)
    (workspace_dir / "app" / "Hacker News page.py").write_text("page")
    (workspace_dir / "Hacker News app.zip").write_text("zip")
    (root / "agent-child" / "Hacker News notes.md").write_text("notes")
    (personal_dir / "unrelated.txt").write_text("other")

    fixture = long_context(runs=5, steps_per_run=3, messages_per_run=7)
    base = upgraded_state(dated_workspace(fixture, WORKSPACE, 3)[0])
    personal = ContextRecord(
        context_id=PERSONAL,
        parent_context_id=None,
        layer=AgentRole.PERSONAL,
        instructions="Personal",
    )
    workspace_record = base.record.model_copy(
        update={
            "parent_context_id": PERSONAL,
            "title": "Hacker News front page",
            "instructions": "Keep the **Hacker News** front page and refresh it daily.",
        }
    )
    delegation = parent_context_channel_id(WORKSPACE, PERSONAL)
    workspace_messages = (
        _message(
            WORKSPACE,
            "person-asks",
            "Make a **Hacker News** app with a refresh button.",
            1_000,
            from_person=True,
        ),
        _message(
            WORKSPACE,
            "agent-delivers",
            "Live: [open Hacker News](/bridge/v1/contexts/app) from Apps.",
            3_000,
            from_person=False,
        ),
        _message(
            WORKSPACE,
            "personal-delegates",
            "Build the Hacker News app in a new workspace.",
            2_000,
            channel_id=delegation,
            from_person=False,
            sender=PERSONAL,
        ),
        _message(
            WORKSPACE,
            "unrelated",
            "The weather is fine.",
            2_500,
            from_person=True,
        ),
    )
    communication = with_messages(
        merge_communication_states(
            base.communication,
            channel_with_members(
                delegation,
                "Parent conversation",
                (context_endpoint(WORKSPACE), context_endpoint(PERSONAL)),
            ),
        ),
        workspace_messages,
    )
    items = (
        _item(WORKSPACE, "build", "Build the Hacker News app", WorkPhase.COMPLETED),
        _item(
            WORKSPACE, "refresh", "Refresh Hacker News each morning", WorkPhase.ACTIVE
        ),
        _item(WORKSPACE, "other", "Tidy the notes", WorkPhase.ACTIVE),
    )
    archive = workspace_dir / "Hacker News app.zip"
    delivered = PublishedResult(
        ref=ResultVersionRef(
            context_id=WORKSPACE,
            result_id=DELIVERED,
            version_id=MessageId("delivered-app-1"),
            version=1,
            name="Hacker News app.zip",
        ),
        file=PublicationFile(
            path=str(archive.resolve()),
            resource=SubmittedResource(
                resource_id=ResourceId("app-archive"),
                name="Hacker News app.zip",
                location=ResourceLocation(
                    context_id=WORKSPACE,
                    root=ResourceLocationRoot.WORKSPACE,
                    path="Hacker News app.zip",
                ),
            ),
        ),
        occurred_at=OccurredAt(2_900),
        run_id=None,
        work_item_id=WorkItemId("build"),
    )
    workspace = base.model_copy(
        update={
            "record": workspace_record,
            "communication": communication,
            "work": WorkState(items=items),
            "results": ResultStore(versions=(delivered,)),
        }
    )
    child = ContextState(
        record=ContextRecord(
            context_id=CHILD,
            parent_context_id=WORKSPACE,
            layer=AgentRole.CHILD,
            instructions="Test the page",
        ),
        work=WorkState(
            items=(
                _item(
                    CHILD, "child-test", "Test the Hacker News page", WorkPhase.ACTIVE
                ),
            )
        ),
    )
    personal_state = ContextState(
        record=personal,
        communication=with_messages(
            operator_channel_state(PERSONAL),
            (
                _message(
                    PERSONAL,
                    "personal-asks",
                    "Summarise the *Hacker News* threads about agents.",
                    500,
                    from_person=True,
                ),
            ),
        ),
    )

    def roots(workspace_root: Path, agent: str) -> ContextFilesystemRoots:
        return ContextFilesystemRoots(
            workspace=workspace_root,
            shared=root / f"agent-{agent}",
            workspace_namespace=FilesystemNamespace.HOST,
        )

    return SearchScenario(
        states={PERSONAL: personal_state, WORKSPACE: workspace, CHILD: child},
        receipts={
            WORKSPACE: ReceiptWorkHistory(
                items=(
                    ReceiptWorkItemHistory(
                        item_id=WorkItemId("build"), updated_at=OccurredAt(2_900)
                    ),
                    ReceiptWorkItemHistory(
                        item_id=WorkItemId("refresh"), updated_at=OccurredAt(3_100)
                    ),
                )
            ),
            CHILD: ReceiptWorkHistory(
                items=(
                    ReceiptWorkItemHistory(
                        item_id=WorkItemId("child-test"), updated_at=OccurredAt(1_500)
                    ),
                )
            ),
        },
        roots={
            PERSONAL: roots(personal_dir, "personal"),
            WORKSPACE: roots(workspace_dir, "workspace"),
            CHILD: roots(workspace_dir, "child"),
        },
        instance_dir=root / "instance",
    )
