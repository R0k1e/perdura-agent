"""An Agent lists, reads back and searches Contexts it was admitted to."""

from collections.abc import Callable
from pathlib import Path
from typing import cast
from unittest.mock import MagicMock

import pytest
from helpers.lived_context import LivedContext, open_lived_context
from perdura.abi.context_resources import (
    ContextGrantExtent,
    ContextResourceGrant,
    ResourceAudience,
    SharedContextResource,
)
from perdura.abi.execution.context_operation_names import ContextHostOperation
from perdura.abi.execution.context_operations import (
    ContextCaller,
    parse_context_request,
)
from perdura.abi.execution.workdir import FileAccess
from perdura.abi.json import JsonObject
from perdura.abi.tool.availability import AgentRole
from perdura.abi.tool.search_plane import SearchPlane
from perdura.app.context_actor_access import (
    ContextAccessDenied,
    require_context_control_access,
)
from perdura.app.context_admission import ContextAdmissionCoordinator
from perdura.app.context_agent_reads import (
    ContextAgentReads,
    context_execution_history,
)
from perdura.app.context_execution_port import ContextExecutionAccess
from perdura.app.context_host_operations import ContextHostOperations
from perdura.kernel.context.archived_code_run import (
    ArchivedCodeRun,
    ArchivedCodeRunStatus,
)
from perdura.kernel.context.code_run_state import (
    CodeRunClaim,
    CodeRunId,
    InferenceAdmission,
)
from perdura.kernel.context.models import ContextDeclarations, ContextRecord
from perdura.kernel.context.now import ContextNow
from perdura.kernel.context.reads import ContextRows
from perdura.kernel.context.resolution import ContextLineage
from perdura.kernel.context.rows import CODE_RUN_RECORD, CODE_RUN_SETTLEMENT, WORK_ITEM
from perdura.kernel.context.work.commands import COMPLETE_WORK, CREATE_WORK
from perdura.kernel.context.work.models import CompleteWorkItem, CreateWorkItem
from perdura.kernel.context.work.origin import WorkItemOrigin
from perdura.kernel.context.work.records import WorkReturn
from perdura.kernel.instance.context_provisioning import ContextDirectory
from perdura.kernel.messaging.message_log import PositionedMessage
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
    WorkItemId,
)
from pydantic import ValidationError

pytestmark = pytest.mark.anyio

PARENT = ContextId("personal")
OWN = ContextId("context-1")
CALLER = ContextCaller(context_id=PARENT, run_id=None, operation_id=OperationId("read"))


class _Admitted:
    """Admits the caller to one Context, which answers from its real store."""

    def __init__(self, context: LivedContext) -> None:
        self._context = context

    async def validate_call(self, *_call: object) -> None: ...

    async def target(
        self, _caller: ContextCaller, context_id: ContextId, _access: object
    ) -> ContextNow:
        if context_id != OWN:
            raise ContextAccessDenied("No grant for the requested Context")
        return await self._context.now()

    async def read[AnswerT](
        self, context_id: ContextId, question: Callable[[ContextRows], AnswerT]
    ) -> AnswerT:
        assert context_id == OWN
        return await self._context.store.read(question)

    async def get_message(
        self, context_id: ContextId, message_id: MessageId
    ) -> PositionedMessage | None:
        return await self._context.get_message(context_id, message_id)


class _Reads:
    def __init__(self, context: LivedContext) -> None:
        self._admitted = admitted = _Admitted(context)
        self.reads = ContextAgentReads(
            access=cast("ContextExecutionAccess", admitted),
            messages=admitted,
            coordinator=ContextAdmissionCoordinator(),
            directory=ContextDirectory,
        )

    async def history(self, *, limit: int = 20, **asked: object) -> JsonObject:
        page = await context_execution_history(
            self._admitted,
            OWN,
            limit=limit,
            timezone_name=None,
            **cast("dict", asked),
        )
        return page.response(OWN)

    async def finds(
        self, query: str, plane: SearchPlane, limit: int | None = None
    ) -> list[JsonObject]:
        found = await self.reads.search(
            CALLER, context_id=OWN, query=query, plane=plane, limit=limit, arguments={}
        )
        assert found["n"] == len(cast("list", found["items"]))
        return cast("list[JsonObject]", found["items"])


def _ids(page: JsonObject | list[JsonObject]) -> list[object]:
    items = page if isinstance(page, list) else cast("list", page["items"])
    return [item["code_run_id"] for item in items]


async def _opened(tmp_path: Path) -> tuple[LivedContext, InferenceAdmission]:
    context = await open_lived_context(tmp_path / "context.db")
    return context, await context.answers(await context.hears("Compare the vendors"))


async def _ran(
    context: LivedContext, inference: InferenceAdmission, name: str, printed: str
) -> CodeRunClaim:
    claim = await context.runs(name, inference, code=f"check_{name}()", title=name)
    await context.ends(claim, value_excerpt=f"value of {name}", stdout_tail=printed)
    return claim


async def _was_released(context: LivedContext, name: str) -> None:
    """Make an ended CodeRun one that a released build ran as a Step."""

    archived = ArchivedCodeRun(
        code_run_id=name,
        status=ArchivedCodeRunStatus.SUCCEEDED,
        code="onboard_vendor()",
        value="42",
        stdout="printed by the old build",
    )
    await context.store.step(lambda tx: tx.put(archived))


async def test_history_goes_back_in_pages_through_both_kinds_of_code(
    tmp_path: Path,
) -> None:
    context, inference = await _opened(tmp_path)
    for name in ("a", "b", "c"):
        await _ran(context, inference, name, f"{name} printed this")
    await _was_released(context, "a")
    await context.runs("still-running", inference)
    reads = _Reads(context)

    newest = await reads.history(limit=2)
    assert _ids(newest) == ["b", "c"]
    assert cast("list", newest["items"])[1] == {
        "code_run_id": "c",
        "source_message_id": "c:submitted",
        "terminal_message_id": "c:settled",
        "code": "check_c()",
        "output": "c printed this",
        "result": "value of c",
        "error": None,
        "status": "succeeded",
    }
    oldest = await reads.history(limit=2, before=newest["next_before"])
    assert oldest["items"] == [
        {
            "code_run_id": "a",
            "step": 0,
            "code": "onboard_vendor()",
            "output": "printed by the old build",
            "result": "42",
            "error": None,
            "status": "succeeded",
        }
    ]
    assert "next_before" not in oldest
    assert (await reads.history(step_seq=0))["items"] == oldest["items"]
    with pytest.raises(LookupError, match="no Step"):
        await reads.history(step_seq=1)
    with pytest.raises(LookupError, match="cursor was not found"):
        await reads.history(before=MessageId("elsewhere"))
    await context.close()


async def test_history_of_a_work_item_names_the_code_that_changed_it(
    tmp_path: Path,
) -> None:
    context, inference = await _opened(tmp_path)
    await _ran(context, inference, "before", "")
    claim = await context.runs("creates", inference)
    call = await context.calls(claim, str(CREATE_WORK), {})
    await context.returns(call, {"work_item_id": "report", "context_id": str(OWN)})
    await context.ends(claim)
    await _ran(context, inference, "after", "")

    page = await _Reads(context).history(limit=1, work_item_id=WorkItemId("report"))
    assert _ids(page) == ["creates"]
    assert "next_before" not in page
    await context.close()


async def test_refs_read_the_records_a_context_entry_names(tmp_path: Path) -> None:
    context, inference = await _opened(tmp_path)
    await _ran(context, inference, "a", "")
    await context.happens(
        CREATE_WORK,
        CreateWorkItem(
            work_item_id=WorkItemId("report"),
            context_id=OWN,
            goal="Compare",
            initial_refs=(),
            origin=WorkItemOrigin.AGENT,
            message_id=MessageId("report-created"),
            occurred_at=OccurredAt(context.time),
        ),
    )
    await context.concludes(inference, "Vendor B is cheaper.")

    refs = ("Compare the vendors", "a", str(inference.origin.operation_id), "report")
    page = await _Reads(context).history(refs=(*refs, "gone"))
    said, code, note, work, gone = cast("list", page["items"])
    assert said["message"]["message_id"] == refs[0]
    assert (code["code"], code["settlement"]["value_excerpt"]) == (
        "check_a()",
        "value of a",
    )
    assert note["inference_note"] == "Vendor B is cheaper."
    held = await context.read(lambda rows: rows.get(WORK_ITEM, "report"))
    assert work["work_item"] == held.model_dump(mode="json")
    assert "last_end" not in work
    assert "missing" in gone

    await context.happens(
        COMPLETE_WORK,
        CompleteWorkItem(
            work_item_id=WorkItemId("report"),
            returned=WorkReturn(value={"cheaper": "B"}),
            message_id=MessageId("report-ended"),
            occurred_at=OccurredAt(context.time),
        ),
    )
    page = await _Reads(context).history(refs=("report",))
    (work,) = cast("list", page["items"])
    assert work["last_end"]["terminal_message_id"] == "report-ended"
    assert work["last_end"]["returned"] == {"value": {"cheaper": "B"}}
    await context.close()


async def test_search_reads_code_results_and_messages(tmp_path: Path) -> None:
    context, inference = await _opened(tmp_path)
    phrase = "The deadline moved"
    await _ran(context, inference, "old", "")
    await _ran(context, inference, "native", "x" * 700 + phrase + "y" * 700)
    await _was_released(context, "old")
    reads = _Reads(context)

    assert _ids(await reads.finds("ONBOARD_vendor", SearchPlane.CODE)) == ["old"]
    assert _ids(await reads.finds("check_", SearchPlane.CODE)) == ["native"]
    assert _ids(await reads.finds("old build", SearchPlane.RESULTS)) == ["old"]
    released_code = await reads.reads.search(
        CALLER,
        context_id=OWN,
        query="ONBOARD_vendor",
        plane=SearchPlane.CODE,
        limit=None,
        arguments={},
    )
    assert released_code["steps"] == [0]
    assert cast("list[JsonObject]", released_code["items"])[0]["step"] == 0
    released_results = await reads.reads.search(
        CALLER,
        context_id=OWN,
        query="old build",
        plane=SearchPlane.RESULTS,
        limit=None,
        arguments={},
    )
    assert released_results["steps"] == [0]
    assert cast("list[JsonObject]", released_results["items"])[0]["step"] == 0
    assert (await reads.history(step_seq=0))["items"][0]["code_run_id"] == "old"
    native_code = await reads.reads.search(
        CALLER,
        context_id=OWN,
        query="check_",
        plane=SearchPlane.CODE,
        limit=None,
        arguments={},
    )
    assert native_code["steps"] == []
    assert "step" not in cast("list[JsonObject]", native_code["items"])[0]
    (found,) = await reads.finds(phrase.lower(), SearchPlane.RESULTS)
    (excerpt,) = cast("list", found["observation"])
    assert phrase in excerpt["text"]
    assert len(excerpt["text"]) <= 600 + len(phrase)
    (said,) = await reads.finds("compare the", SearchPlane.MESSAGES)
    assert said["message_id"] == "Compare the vendors"
    # The model reads who wrote a message, so a search finds it by that.
    assert await reads.finds("from the person", SearchPlane.MESSAGES, 1) == [said]

    with pytest.raises(ContextAccessDenied):
        await reads.reads.search(
            CALLER,
            context_id=ContextId("a-child-of-it"),
            query="vendor",
            plane=SearchPlane.MESSAGES,
            limit=10,
            arguments={},
        )
    await context.close()


async def test_search_refuses_descendant_without_subtree_control_grant(
    tmp_path: Path,
) -> None:
    """A NODE grant on a workspace does not let search read its descendant."""

    context, _inference = await _opened(tmp_path)
    try:
        child_id = ContextId("descendant-1")
        personal_record = ContextRecord(
            context_id=PARENT,
            parent_context_id=None,
            layer=AgentRole.PERSONAL,
            title="Personal",
            instructions="",
        )
        root_record = ContextRecord(
            context_id=OWN,
            parent_context_id=PARENT,
            layer=AgentRole.WORKSPACE,
            title="Workspace",
            instructions="",
            declarations=ContextDeclarations(
                resource_grants=(
                    ContextResourceGrant(
                        resource=SharedContextResource.CONTEXT,
                        audience=ResourceAudience.CONTEXT,
                        grantee_context_id=PARENT,
                        export_id=None,
                        access=FileAccess.READ_ONLY,
                        extent=ContextGrantExtent.NODE,
                    ),
                )
            ),
        )
        child_record = ContextRecord(
            context_id=child_id,
            parent_context_id=OWN,
            layer=AgentRole.CHILD,
            title="Child",
            instructions="",
        )
        lineages = {
            OWN: ContextLineage(nodes=(personal_record, root_record)),
            child_id: ContextLineage(
                nodes=(personal_record, root_record, child_record)
            ),
        }

        class _LineageCheckedAccess(_Admitted):
            async def target(
                self, caller: ContextCaller, context_id: ContextId, access: FileAccess
            ) -> ContextNow:
                require_context_control_access(
                    lineages[context_id], caller.context_id, access
                )
                return await context.now()

        checked = _LineageCheckedAccess(context)
        reads = ContextAgentReads(
            access=cast("ContextExecutionAccess", checked),
            messages=checked,
            coordinator=ContextAdmissionCoordinator(),
            directory=ContextDirectory,
        )

        allowed = await reads.search(
            CALLER,
            context_id=OWN,
            query="compare",
            plane=SearchPlane.MESSAGES,
            limit=10,
            arguments={},
        )
        assert allowed["n"] == 1
        with pytest.raises(ContextAccessDenied):
            await reads.search(
                CALLER,
                context_id=child_id,
                query="compare",
                plane=SearchPlane.MESSAGES,
                limit=10,
                arguments={},
            )
    finally:
        await context.close()


async def test_a_search_goes_on_past_one_page_of_code(tmp_path: Path) -> None:
    context, inference = await _opened(tmp_path)
    await _ran(context, inference, "a", "dense " * 400)
    record, outcome = await context.read(
        lambda rows: (
            rows.get(CODE_RUN_RECORD, "a"),
            rows.get(CODE_RUN_SETTLEMENT, "a"),
        )
    )

    def copies(tx) -> None:
        for number in range(1, 230):
            name = CodeRunId(f"copy-{number}")
            claim = outcome.claim.model_copy(update={"code_run_id": name})
            tx.put(
                record.model_copy(update={"code_run_id": name, "seq": number}),
                outcome.model_copy(update={"claim": claim}),
            )

    await context.store.step(copies)
    reads = _Reads(context)
    # A native item states its code, which the copies have none of.
    with pytest.raises(LookupError, match="holds no such code"):
        await reads.finds("dense", SearchPlane.RESULTS)
    (only,) = await reads.finds("dense", SearchPlane.RESULTS, 1)
    assert len(cast("list", only["observation"])) == 3
    for number in range(1, 230):
        await _was_released(context, f"copy-{number}")
    assert len(await reads.finds("onboard", SearchPlane.CODE)) == 229
    await context.close()


async def test_children_are_listed_as_they_are(tmp_path: Path) -> None:
    context = await open_lived_context(
        tmp_path / "context.db", parent=PARENT, layer=AgentRole.WORKSPACE
    )
    listed = await _Reads(context).reads.list(
        CALLER, include_archived=False, context_ids=(OWN, ContextId("hidden"))
    )
    (child,) = cast("list", listed["items"])
    assert (child["context_id"], child["parent_context_id"]) == (OWN, PARENT)
    await context.close()


async def test_an_unknown_plane_is_refused_before_anything_is_read() -> None:
    reads = MagicMock()
    host = ContextHostOperations(
        workspaces=MagicMock(),
        instance=MagicMock(),
        deliveries=MagicMock(),
        access=MagicMock(),
        coordinator=ContextAdmissionCoordinator(),
        reads=reads,
        settings=MagicMock(),
        secrets=MagicMock(),
        plugins=MagicMock(),
        capabilities=MagicMock(),
        run_control=MagicMock(),
        lifecycle=MagicMock(),
        messages=MagicMock(),
    )
    with pytest.raises(ValidationError, match="plane"):
        await host.prepare(
            ContextHostOperation.SEARCH,
            parse_context_request(
                ContextHostOperation.SEARCH,
                {"context_id": OWN, "query": "x", "plane": "reasoning", "limit": 10},
            ),
            ctx=MagicMock(),
        )
    assert reads.mock_calls == []
