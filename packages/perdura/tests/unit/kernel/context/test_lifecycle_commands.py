"""A Context closes once its own work has ended, and opens again only when asked."""

from pathlib import Path

import pytest
from helpers.context_store import CONTEXT, SOURCE
from helpers.lived_context import LivedContext, open_lived_context
from perdura.abi.context import ContextLifecycle
from perdura.abi.execution.sandbox_policy import AlwaysAllowEntry, EscalationKind
from perdura.abi.plugin.permission import (
    ContextPermissionObject,
    ObjectPermissionRule,
    PermissionLevel,
    PermissionRuleLifetime,
    PermissionRuleProvenance,
)
from perdura.abi.tool.availability import AgentRole
from perdura.kernel.context.code_run_state import CodeRunClaim, InferencePhase
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.current_state_records import ContextWorkspaceGrants
from perdura.kernel.context.inference_admission import (
    TERMINATE_INFERENCE,
    TerminateInference,
)
from perdura.kernel.context.lifecycle_commands import (
    FINALIZE_CONTEXT_CLOSE,
    REOPEN_CONTEXT,
    REQUEST_CONTEXT_CLOSE,
    FinalizeContextClose,
    ReopenContext,
    RequestContextClose,
)
from perdura.kernel.context.lifecycle_rows import LIFECYCLE_COMMANDS
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.now import ContextNow, context_now
from perdura.kernel.context.open_lineage import (
    ContextLifecycleRefusalReason,
    ContextLifecycleRefused,
)
from perdura.kernel.context.resolution import ContextLineage
from perdura.kernel.context.rows import CONTEXT as CONTEXT_KIND
from perdura.kernel.context.rows import ContextTransaction, context_record
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID
from perdura.primitive.identities import ContextId, MessageId, OccurredAt

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.context")]

PARENT = ContextId("parent")
FOREIGN = ContextId("foreign")


async def _now(context: LivedContext) -> ContextNow:
    return await context.read(context_now)


def _parent(lifecycle: ContextLifecycle) -> ContextRecord:
    return ContextRecord(
        context_id=PARENT,
        parent_context_id=None,
        layer=AgentRole.PERSONAL,
        title="Parent",
        instructions="",
        lifecycle=lifecycle,
    )


async def test_a_close_ends_what_was_granted_for_the_work_and_keeps_the_rest(
    tmp_path: Path,
) -> None:
    context = await open_lived_context(tmp_path / "context.db")

    def rule(name: str, lifetime: PermissionRuleLifetime) -> ObjectPermissionRule:
        for_a_task = lifetime is PermissionRuleLifetime.TASK
        return ObjectPermissionRule(
            id=name,
            object=ContextPermissionObject(
                instance_id=LOCAL_INSTANCE_ID, context_id=FOREIGN
            ),
            level=PermissionLevel.READ,
            lifetime=lifetime,
            owner_context_id=CONTEXT,
            goal_epoch=0 if for_a_task else None,
            provenance=PermissionRuleProvenance.APPROVED_REQUEST
            if for_a_task
            else PermissionRuleProvenance.OPERATOR_EDIT,
            approval_message_id=MessageId("approved") if for_a_task else None,
        )

    grant = AlwaysAllowEntry(kind=EscalationKind.WRITE_OUTSIDE, target="/srv/notes")
    lasting = rule("lasting", PermissionRuleLifetime.CONTINUING)

    def granted(tx: ContextTransaction) -> None:
        tx.put(
            ContextWorkspaceGrants(entries=(grant,)),
            rule("task", PermissionRuleLifetime.TASK),
            lasting,
        )

    await context.store.step(granted)
    await context.hears("Keep this")

    await context.asked_to_close()
    closing = await _now(context)
    assert closing.record.lifecycle is ContextLifecycle.CLOSING
    assert closing.record.revision == 1
    assert closing.workspace_grants == (grant,)
    assert len(closing.record.declarations.permissions.rules) == 2

    before = await context.store.everything()
    await context.happens(
        FINALIZE_CONTEXT_CLOSE, await context.changes(FinalizeContextClose)
    )
    closed = await _now(context)
    assert closed.record.lifecycle is ContextLifecycle.CLOSED
    assert closed.record.revision == 2
    assert closed.record.permission_goal_epoch == 1
    assert closed.workspace_grants == ()
    assert closed.record.declarations.permissions.rules == (lasting,)
    after = await context.store.everything()
    assert after["message"] == before["message"]
    assert after["input"] == before["input"]
    await context.close()


async def test_a_close_waits_for_the_inference_and_for_its_code(
    tmp_path: Path,
) -> None:
    context = await open_lived_context(tmp_path / "context.db")

    async def finalizes() -> None:
        await context.happens(
            FINALIZE_CONTEXT_CLOSE, await context.changes(FinalizeContextClose)
        )

    with pytest.raises(ContextCommandRefused, match="Only a closing Context"):
        await finalizes()
    inference = await context.answers(await context.hears("Work"))
    claim: CodeRunClaim = await context.runs("code", inference)
    await context.asked_to_close()
    with pytest.raises(ContextCommandRefused, match="every submitted CodeRun"):
        await finalizes()
    await context.ends(claim)
    with pytest.raises(ContextCommandRefused, match="every owned execution"):
        await finalizes()
    await context.happens(
        TERMINATE_INFERENCE,
        TerminateInference(
            context_id=CONTEXT,
            inference_id=inference.origin.operation_id,
            phase=InferencePhase.CANCELLED,
            message_id=MessageId("cancelled"),
            occurred_at=OccurredAt(context.time),
            source=SOURCE,
        ),
    )
    await finalizes()
    assert (await _now(context)).record.lifecycle is ContextLifecycle.CLOSED
    await context.close()


@pytest.mark.parametrize("wrong", ("context", "revision"))
async def test_a_change_meant_for_something_else_is_refused(
    tmp_path: Path, wrong: str
) -> None:
    context = await open_lived_context(tmp_path / "context.db")

    async def refuses(name, change, **fields) -> None:
        held = (await _now(context)).record
        misplaced = (
            {"context_id": FOREIGN}
            if wrong == "context"
            else {"expected_revision": held.revision + 1}
        )
        with pytest.raises(ContextCommandRefused, match=r"another Context|is stale"):
            await context.happens(
                name, await context.changes(change, **fields, **misplaced)
            )
        assert (await _now(context)).record == held

    await refuses(REQUEST_CONTEXT_CLOSE, RequestContextClose)
    await context.asked_to_close()
    await refuses(FINALIZE_CONTEXT_CLOSE, FinalizeContextClose)
    await context.happens(
        FINALIZE_CONTEXT_CLOSE, await context.changes(FinalizeContextClose)
    )
    lineage = ContextLineage(nodes=(await context.read(context_record),))
    await refuses(REOPEN_CONTEXT, ReopenContext, lineage=lineage)
    await context.close()


async def test_only_a_closed_context_opens_again(tmp_path: Path) -> None:
    context = await open_lived_context(tmp_path / "context.db")
    with pytest.raises(ContextCommandRefused, match="Only a closed Context"):
        await context.reopens()
    await context.asked_to_close()
    with pytest.raises(ContextCommandRefused, match="Only a closed Context"):
        await context.reopens()
    await context.happens(
        FINALIZE_CONTEXT_CLOSE, await context.changes(FinalizeContextClose)
    )
    declared = (await _now(context)).record.declarations
    await context.reopens()
    opened = (await _now(context)).record
    assert (opened.lifecycle, opened.revision) == (ContextLifecycle.OPEN, 3)
    assert opened.declarations == declared
    await context.close()


@pytest.mark.parametrize(
    "lifecycle", (ContextLifecycle.CLOSING, ContextLifecycle.CLOSED)
)
async def test_a_context_stays_closed_under_an_ancestor_that_is_not_open(
    tmp_path: Path, lifecycle: ContextLifecycle
) -> None:
    child = await open_lived_context(tmp_path / "child.db", parent=PARENT)
    await child.closes()
    with pytest.raises(ContextLifecycleRefused) as refused:
        await child.reopens(_parent(lifecycle))
    assert refused.value.reason is ContextLifecycleRefusalReason.ANCESTOR_NOT_OPEN
    assert (refused.value.context_id, refused.value.lifecycle) == (PARENT, lifecycle)
    await child.reopens(_parent(ContextLifecycle.OPEN))
    assert (await _now(child)).record.lifecycle is ContextLifecycle.OPEN
    await child.close()


async def test_a_reopen_checks_the_lineage_and_a_retry_does_not_ask_for_it(
    tmp_path: Path,
) -> None:
    child = await open_lived_context(tmp_path / "child.db", parent=PARENT)
    before_close = await child.read(context_record)
    await child.closes()
    parent = _parent(ContextLifecycle.OPEN)
    stale = await child.changes(
        ReopenContext, lineage=ContextLineage(nodes=(parent, before_close))
    )
    with pytest.raises(ContextCommandRefused, match="lineage is stale"):
        await child.happens(REOPEN_CONTEXT, stale)

    held = await child.read(context_record)
    asked = await child.changes(
        ReopenContext, lineage=ContextLineage(nodes=(parent, held))
    )
    first = await child.store.run(
        LIFECYCLE_COMMANDS, REOPEN_CONTEXT, asked, command_id="reopen"
    )
    renamed = parent.model_copy(update={"title": "Renamed", "revision": 4})
    retried = await child.store.run(
        LIFECYCLE_COMMANDS,
        REOPEN_CONTEXT,
        asked.model_copy(update={"lineage": ContextLineage(nodes=(renamed, held))}),
        command_id="reopen",
    )
    assert retried.transaction is None
    assert retried.receipt == first.receipt
    await child.close()


@pytest.mark.parametrize("finished", (False, True))
async def test_a_person_archives_once_what_a_reclaim_closes(
    tmp_path: Path, finished: bool
) -> None:
    context = await open_lived_context(tmp_path / "context.db")
    if finished:
        await context.closes()
    else:
        await context.asked_to_close()
    reclaimed = await _now(context)
    assert not reclaimed.reclaim_archived
    with pytest.raises(ContextCommandRefused, match="Context is not open"):
        await context.asked_to_close()

    await context.asked_to_close(by_a_person=True)
    archived = await _now(context)
    assert archived.reclaim_archived
    assert archived.record == reclaimed.record
    with pytest.raises(ContextCommandRefused, match="does not match"):
        await context.asked_to_close(by_a_person=True)

    if not finished:
        await context.happens(
            FINALIZE_CONTEXT_CLOSE, await context.changes(FinalizeContextClose)
        )
        assert (await _now(context)).reclaim_archived
    await context.reopens()
    assert not (await _now(context)).reclaim_archived
    await context.close()


@pytest.mark.parametrize(
    "expected,taken", ((0, True), (1, True), (2, True), (3, False))
)
async def test_an_archive_names_a_revision_of_the_close_it_saw(
    tmp_path: Path, expected: int, taken: bool
) -> None:
    context = await open_lived_context(tmp_path / "context.db")
    await context.closes()
    request = (await _archives(context)).model_copy(
        update={"expected_revision": expected}
    )
    if taken:
        await context.happens(REQUEST_CONTEXT_CLOSE, request)
    else:
        with pytest.raises(ContextCommandRefused, match="does not match"):
            await context.happens(REQUEST_CONTEXT_CLOSE, request)
    assert (await _now(context)).reclaim_archived is taken
    await context.close()


async def test_a_context_that_never_opened_does_not_close(
    tmp_path: Path,
) -> None:
    context = await open_lived_context(tmp_path / "context.db")

    def never_opened(tx: ContextTransaction) -> None:
        held = tx.get(CONTEXT_KIND, str(CONTEXT))
        assert held is not None
        tx.put(held.model_copy(update={"opened_message_id": None}))

    await context.store.step(never_opened)
    with pytest.raises(ContextCommandRefused, match="has not opened"):
        await context.asked_to_close()
    await context.close()


async def _archives(context: LivedContext) -> RequestContextClose:
    person = SOURCE.model_copy(update={"component_id": "context.lifecycle.operator"})
    return await context.changes(RequestContextClose, source=person)
