"""What the pages of one Context say: who it is, who answers, and its apps."""

from collections.abc import AsyncGenerator
from pathlib import Path

import pytest
from helpers.context_execution import responsible_descriptor
from helpers.context_store import CONTEXT
from helpers.dashboard_queries import dashboard_queries
from helpers.instance_rows import after_commands, instance_rows
from helpers.lived_context import LivedContext, open_lived_context
from helpers.stored_context import StoredContext
from perdura.abi.plugin.endpoint import context_endpoint_id
from perdura.abi.tool.availability import AgentRole
from perdura.app.application_boundary import (
    BoundaryCallContext,
    BoundarySourcePlane,
    BoundaryTraceContext,
)
from perdura.app.context_dashboard_queries import ContextDashboardQueries
from perdura.contracts.dashboard.contexts import DashboardContextApplicationView
from perdura.kernel.context.models import ContextDeclarations
from perdura.kernel.context.now import ContextNow
from perdura.kernel.instance.context_provisioning import (
    ContextDirectory,
    ContextDirectoryEntry,
    ContextProvisioningIntent,
    ContextProvisioningPhase,
)
from perdura.kernel.instance.dashboard_seen import (
    DashboardSeenRecord,
    InstanceDashboardSeenState,
    RecordDashboardSeen,
)
from perdura.primitive.dashboard_seen import DashboardSeenKind
from perdura.primitive.identities import (
    ContextId,
    DashboardDescriptorId,
    InferenceAddress,
    MessageId,
    OccurredAt,
    OperationId,
    PluginName,
    PluginVersion,
    PrincipalId,
    RequestId,
)

_CALL = BoundaryCallContext(
    request_id=RequestId("read"),
    principal_id=PrincipalId("reader"),
    capabilities=frozenset(),
    source_plane=BoundarySourcePlane.DASHBOARD,
    trace_context=BoundaryTraceContext(),
)
_APP_OPENED = OccurredAt(1)


class _Pages(StoredContext):
    """The personal Context as the Dashboard reaches it, with one app."""

    def __init__(self, context: LivedContext) -> None:
        super().__init__(context.store)
        self.app_owner = CONTEXT
        self.app_revision = 1

    async def directory(self, _call: BoundaryCallContext) -> ContextDirectory:
        return ContextDirectory(
            personal_context_id=CONTEXT,
            entries=(
                ContextDirectoryEntry(
                    intent=ContextProvisioningIntent(
                        context_id=CONTEXT,
                        parent_context_id=None,
                        layer=AgentRole.PERSONAL,
                        operation_id=OperationId("create"),
                        title=None,
                        instructions="",
                        initial_responsible=responsible_descriptor(CONTEXT),
                        initial_declarations=ContextDeclarations(),
                        parent_endpoint=None,
                    ),
                    provisioning_message_id=MessageId("provisioned"),
                    phase=ContextProvisioningPhase.READY,
                    opened_message_id=MessageId("opened"),
                ),
            ),
        )

    async def workspace_folder(
        self, _call: BoundaryCallContext, _context_id: ContextId
    ) -> None:
        return None

    async def applications(
        self,
        _call: BoundaryCallContext,
        _state: ContextNow,
        inference_id: InferenceAddress | None = None,
    ) -> tuple[DashboardContextApplicationView, ...]:
        return (
            DashboardContextApplicationView(
                context_id=self.app_owner,
                inference_id=inference_id,
                id=DashboardDescriptorId("reading-desk"),
                title="Reading desk",
                src="/bridge/v1/contexts/grant/personal/plugins/desk/index.html",
                content_revision=self.app_revision,
                icon=None,
                plugin_name=PluginName("desk"),
                plugin_version=PluginVersion("1.0.0"),
                bridge=None,
                unavailable_reason=None,
            ),
        )


@pytest.fixture
async def context(tmp_path: Path) -> AsyncGenerator[LivedContext]:
    opened = await open_lived_context(tmp_path / "context")
    yield opened
    await opened.close()


def _queries(pages: _Pages, **options: object) -> ContextDashboardQueries:
    return dashboard_queries(pages, clock=lambda: OccurredAt(10), **options)


async def test_the_personal_page_and_the_details_name_the_same_context(
    context: LivedContext,
) -> None:
    queries = _queries(_Pages(context))

    personal = await queries.personal(_CALL)
    detail = await queries.detail(_CALL, CONTEXT)

    assert personal.context_id == detail.context_id == CONTEXT
    assert personal.title == detail.title == "Perdura"
    assert personal.responsible is not None
    assert personal.responsible.endpoint_id == context_endpoint_id(CONTEXT)
    assert detail.responsible == personal.responsible
    assert detail.created_at == OccurredAt(0.5)
    assert detail.application_count == 1
    assert not detail.reopens_on_message


async def test_a_page_refuses_the_app_of_another_context(context: LivedContext) -> None:
    pages = _Pages(context)
    pages.app_owner = ContextId("foreign")
    queries = _queries(pages)

    with pytest.raises(ValueError, match="another Context"):
        await queries.detail(_CALL, CONTEXT)
    with pytest.raises(ValueError, match="another Context"):
        await queries.applications(_CALL, CONTEXT)


async def test_apps_are_listed_for_a_context_or_for_one_of_its_inferences(
    context: LivedContext,
) -> None:
    await context.answers(await context.hears("hello"), inference_id="first")
    queries = _queries(_Pages(context))

    listed = await queries.applications(_CALL, CONTEXT)
    assert [item.title for item in listed.items] == ["Reading desk"]
    first = InferenceAddress("first")
    of_one = await queries.applications(_CALL, CONTEXT, first)
    assert [item.inference_id for item in of_one.items] == [first]
    with pytest.raises(LookupError, match="missing"):
        await queries.applications(_CALL, CONTEXT, InferenceAddress("missing"))


async def test_an_app_is_unseen_until_its_revision_is_viewed(
    context: LivedContext,
) -> None:
    pages = _Pages(context)
    seen = [InstanceDashboardSeenState()]
    queries = _queries(pages, dashboard_seen=lambda: seen[-1])

    async def unseen() -> bool:
        return (await queries.applications(_CALL, CONTEXT)).items[0].unseen

    assert await unseen()
    seen.append(
        after_commands(
            instance_rows(dashboard_seen=seen[-1]),
            RecordDashboardSeen(
                record=DashboardSeenRecord(
                    kind=DashboardSeenKind.APPLICATION,
                    context_id=CONTEXT,
                    subject="reading-desk",
                    version=1,
                ),
                message_id=MessageId("reading-desk-seen"),
                occurred_at=_APP_OPENED,
            ),
        ).dashboard_seen
    )
    assert not await unseen()
    pages.app_revision = 2
    assert await unseen()
