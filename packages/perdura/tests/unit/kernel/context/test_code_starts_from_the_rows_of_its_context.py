"""What a CodeRun is given of its Context comes from the rows, at one position."""

from pathlib import Path

import pytest
from helpers.context_store import CONTEXT, SOURCE, open_context_store
from helpers.lived_context import LivedContext, open_lived_context
from helpers.work_rows import (
    completes,
    delivered,
    resource,
    subscribes,
    work_item,
)
from perdura.abi.context import ResultRef
from perdura.abi.notice.message import Message, MessageMeta
from perdura.abi.resource_attachment import SubmittedResource
from perdura.abi.tool.availability import AgentRole
from perdura.kernel.communication.context_opening import (
    operator_channel_id,
    parent_context_channel_id,
)
from perdura.kernel.context.code_run_binding_rows import code_run_context_binding
from perdura.kernel.context.code_run_state import CodeRunClaim
from perdura.kernel.context.context_view_rows import context_view
from perdura.kernel.context.events.models import EventSubscriptionStatus
from perdura.kernel.context.namespace_rows import namespace_lineage
from perdura.kernel.context.observation_rows import (
    context_read_observation,
    with_recorded_result,
)
from perdura.kernel.context.rows import CHANNEL, CODE_RUN_SETTLEMENT, NAMESPACE
from perdura.kernel.context.work.commands import COMPLETE_WORK
from perdura.kernel.context.work.item_rows import WORK_COMMANDS
from perdura.kernel.context.work.messages import WORK_COMPLETED
from perdura.kernel.context.work.models import WorkCompleted, WorkResultVersion
from perdura.kernel.context.work.records import WorkResultHead
from perdura.kernel.execution.grounded_write_gate import GroundedWriteVersion
from perdura.kernel.execution.namespace_generation import (
    NamespaceGenerationCommit,
    NamespaceGenerationRef,
)
from perdura.primitive.identities import (
    ContextId,
    LogPosition,
    MessageId,
    OccurredAt,
    ResourceId,
    WorkItemId,
)

PARENT = ContextId("parent")


async def _commits(context: LivedContext, name: str) -> CodeRunClaim:
    """Code runs and saves the namespace that replaces the one before it."""

    claim = await context.runs(name)
    head = await context.store.read(lambda rows: rows.get(NAMESPACE, "singleton"))
    await context.ends(
        claim,
        namespace_commit=NamespaceGenerationCommit(
            generation=NamespaceGenerationRef(
                step_terminal_message_id=MessageId(f"{name}:settled"),
                manifest_sha256="a" * 64,
            ),
            predecessor=head,
        ),
    )
    return claim


async def test_a_lineage_names_the_newest_saved_namespaces(tmp_path: Path) -> None:
    context = await open_lived_context(tmp_path / "domain.db")
    assert await context.read(lambda rows: namespace_lineage(rows, 2)) == ()

    claims = [await _commits(context, name) for name in ("one", "two", "three")]
    await context.ends(await context.runs("saves-nothing"))

    async def lineage(keep: int) -> list[MessageId | None]:
        found = await context.read(lambda rows: namespace_lineage(rows, keep))
        return [entry.code_run_claim_id for entry in found]

    newest_first = [claim.claim_id for claim in reversed(claims)]
    assert await lineage(2) == newest_first[:2]
    assert await lineage(9) == newest_first
    with pytest.raises(ValueError, match="at least one"):
        await lineage(0)

    # The head alone needs no settlement; a link that has none is not skipped.
    two = await context.read(lambda rows: rows.get(CODE_RUN_SETTLEMENT, "two"))
    await context.store.step(lambda tx: tx.delete(two))
    assert await lineage(2) == newest_first[:2]
    with pytest.raises(ValueError, match="no matching settlement"):
        await lineage(3)
    await context.close()


async def test_code_edits_the_staged_lists_only_inside_its_maintenance(
    tmp_path: Path,
) -> None:
    context = await open_lived_context(tmp_path / "domain.db")
    asked = await context.hears("Water the beds")
    before = await context.read(context_view)
    maintenance = await context.maintains(asked)
    inference_id = maintenance.origin.operation_id
    await context.hears("And the pots")

    staged = await context.read(
        lambda rows: context_view(rows, maintenance_inference=inference_id)
    )
    live = await context.read(context_view)
    other = await context.read(
        lambda rows: context_view(rows, maintenance_inference="another")
    )

    assert staged.maintenance and not live.maintenance
    assert other == live
    assert staged.tail == before.tail
    assert len(live.tail) == len(before.tail) + 1
    assert staged.standing == live.standing == before.standing
    # What waits for an Inference is current state, with the digest of its text.
    assert {entry.id for entry in live.state} == live.state_facts.keys()
    assert "inbox:And the pots" in live.state_facts
    await context.close()


async def test_code_knows_its_channels_and_what_it_read(tmp_path: Path) -> None:
    context = await open_lived_context(
        tmp_path / "domain.db", parent=PARENT, layer=AgentRole.WORKSPACE
    )
    small, large = (
        GroundedWriteVersion(path=path, sha256="b" * 64, byte_size=size)
        for path, size in (("/w/small", 10), ("/w/large", 1_000))
    )
    await context.store.step(lambda tx: tx.put(small, large))

    async def binding():
        return await context.read(
            lambda rows: code_run_context_binding(
                rows,
                workspace=Path("/w"),
                agentdir=Path("/a"),
                userdir=Path("/u"),
                user_timezone="Asia/Shanghai",
                threshold_bytes=100,
            )
        )

    bound = await binding()
    assert bound.context_id == CONTEXT
    assert bound.dashboard_channel_id == operator_channel_id(CONTEXT)
    assert bound.parent is not None
    assert bound.parent.channel_id == parent_context_channel_id(CONTEXT, PARENT)
    assert [grant.path for grant in bound.grounded_write_grants] == ["/w/small"]

    async def ends(channel_id: str) -> None:
        channel = await context.read(lambda rows: rows.get(CHANNEL, channel_id))
        assert channel is not None
        await context.store.step(lambda tx: tx.delete(channel))

    await ends(str(bound.parent.channel_id))
    assert (await binding()).parent is None
    await ends(str(bound.dashboard_channel_id))
    with pytest.raises(ValueError, match="no canonical operator Channel"):
        await binding()
    await context.close()


async def test_an_observed_context_shows_its_plan_and_newest_file(
    tmp_path: Path,
) -> None:
    file = resource("r1", body="one")
    store = await open_context_store(
        tmp_path / "domain.db",
        file,
        work_item("plan"),
        work_item("other"),
        subscribes("watch", "plan"),
        subscribes("over", "plan").model_copy(
            update={"status": EventSubscriptionStatus.CANCELLED}
        ),
    )
    await store.run(
        WORK_COMMANDS,
        COMPLETE_WORK,
        completes("plan", "done", files=(delivered("a.md", file),), title="The plan"),
        command_id="done",
    )

    observed = await store.read(context_read_observation)
    assert observed.recorded is None
    seen = observed.observation
    assert [(item.work_item_id, item.phase) for item in seen.plan] == [
        ("plan", "completed"),
        ("other", "active"),
    ]
    assert [item.subscription_id for item in seen.active_subscriptions] == ["watch"]
    assert seen.latest_result is not None
    assert seen.latest_result.title == "The plan"
    assert [item.resource_id for item in seen.latest_result.resources] == ["r1"]
    await store.log.close()


class _Messages:
    def __init__(self, *messages: Message) -> None:
        self._held = {message.meta.id: message for message in messages}

    async def get_message(self, _context_id: ContextId, message_id: MessageId):
        message = self._held.get(message_id)
        return None if message is None else (LogPosition(1), 1, message)


async def test_a_result_of_an_older_form_is_read_from_its_message(
    tmp_path: Path,
) -> None:
    at = OccurredAt(7.0)
    attached = SubmittedResource(resource_id=ResourceId("r1"), name="a.md")
    completion = Message(
        meta=MessageMeta(
            id=MessageId("late"), name=WORK_COMPLETED, source=SOURCE, at=at
        ),
        data=WorkCompleted(
            work_item_id=WorkItemId("old"),
            result=WorkResultVersion(
                version=1,
                goal="Do old",
                done_when=None,
                title="Kept",
                resources=(attached,),
            ),
        ),
    )

    def head(message: str, completed_at: float) -> WorkResultHead:
        return WorkResultHead(
            version=1,
            message_id=MessageId(message),
            title="Kept",
            completed_at=OccurredAt(completed_at),
            file_count=1,
            files=("a.md",),
        )

    store = await open_context_store(
        tmp_path / "domain.db",
        work_item("old", results=(head("late", 7.0),)),
        work_item("older", results=(head("early", 2.0),)),
    )
    observed = await store.read(context_read_observation)
    assert observed.observation.latest_result is None

    whole = await with_recorded_result(observed, _Messages(completion))
    assert whole.latest_result is not None
    assert whole.latest_result.ref == ResultRef(
        context_id=CONTEXT, work_item_id=WorkItemId("old"), version=1
    )
    assert (whole.latest_result.at, whole.latest_result.resources) == (at, (attached,))
    with pytest.raises(ValueError, match="Message is absent"):
        await with_recorded_result(observed, _Messages())
    await store.log.close()
