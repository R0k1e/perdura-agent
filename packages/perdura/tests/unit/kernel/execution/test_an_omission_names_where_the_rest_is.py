"""Agent-visible omissions name where the rest is.

Each test reads a cut through `read_omission` and states what the Agent or the value
store can recover.
"""

from __future__ import annotations

import ast
import hashlib
from pathlib import Path
from types import SimpleNamespace

import pytest
from helpers.authorized_memory_store import AuthorizedMemoryStore
from helpers.builtin_plugins import builtin_implementations
from perdura.abi.execution.long_text import (
    LongTextMarker,
    LongTextMarkerBody,
    parse_long_text_marker,
)
from perdura.abi.execution.python_value import PythonValueId, PythonValueRef
from perdura.abi.execution.syscall import OperationPhase
from perdura.abi.notice.agent_context import AgentContext
from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_name import parse_message_name
from perdura.abi.notice.message_transform import (
    AgentViewContext,
    AgentVisibleMessage,
    AgentVisibleMessageMeta,
)
from perdura.abi.plugin.file_shown import FILE_SHOWN, FileShownFact
from perdura.abi.plugin.upstream_error import CREDENTIAL_MASK, upstream_error_text
from perdura.abi.tool.handle_ready import ShellInvocationIdentity
from perdura.infra.persistence.context.layout import folded_stdout_path
from perdura.infra.runtime.execution.long_text_spill import spill_json_value
from perdura.infra.runtime.execution.step_text_output import folded_stdout_agent_place
from perdura.infra.runtime.execution.task_environment import stderr_text
from perdura.infra.runtime.python_value_repository import (
    FilesystemPythonValueRepository,
)
from perdura.kernel.execution.agent_observation_rendering import render_observations
from perdura.kernel.execution.agent_prompt_mailbox_fold import render_gist
from perdura.plugins.builtin.file.shown_message import FileShownPresentation
from perdura.plugins.builtin.llm_wiki.store import INDEX_FILE_NAME
from perdura.plugins.tool.handle_completion_tasks import CompletionSettlement
from perdura.primitive.identities import (
    MessageId,
    OccurredAt,
    OperationId,
    ResourceId,
    RuntimeComponentId,
    StepSeq,
)
from perdura.primitive.text import (
    MAILBOX_ITEM_TEXT_CHAR_LIMIT,
    NOT_RECOVERABLE,
    OBSERVATION_TEXT_CHAR_LIMIT,
    Keep,
    RecoveryKind,
    fold_text,
    read_omission,
)

_CREDENTIAL = "sk-configured-credential-0123456789"  # pragma: allowlist secret
_COORDINATE = "me.mailbox[3][1]"


def _omissions(text: str) -> tuple[object, ...]:
    return tuple(
        parsed
        for line in text.splitlines()
        if (parsed := read_omission(line.removeprefix("# "))) is not None
    )


def _excerpt(line: str) -> str:
    prefix = "gist_excerpt = "
    assert line.startswith(prefix)
    return ast.literal_eval(line.removeprefix(prefix))


def test_a_spilled_long_string_names_its_gist_and_keeps_the_body(
    tmp_path: Path,
) -> None:
    repository = FilesystemPythonValueRepository(tmp_path)
    text = "s" * (OBSERVATION_TEXT_CHAR_LIMIT + 8)
    spilled = spill_json_value(text, repository=repository, created_at=OccurredAt(1.0))
    marker = parse_long_text_marker(spilled)
    assert marker is not None
    assert repository.read_text(marker.long_text.ref) == text

    stored = _omissions(marker.long_text.display)
    assert len(stored) == 1
    assert stored[0].recovery is RecoveryKind.PLACE
    assert stored[0].target == str(marker.long_text.ref.python_value_id)

    rendered = render_gist(spilled, coordinate=_COORDINATE)
    shown = _omissions("\n".join(rendered.guide))
    assert len(shown) == 1
    assert shown[0].recovery is RecoveryKind.PLACE
    assert shown[0].target == f"{_COORDINATE}.gist"
    assert shown[0].count == len(text) - MAILBOX_ITEM_TEXT_CHAR_LIMIT


def test_an_old_not_recoverable_display_is_retargeted_to_the_gist() -> None:
    body = "o" * (OBSERVATION_TEXT_CHAR_LIMIT + 1)
    display = fold_text(
        body,
        limit=MAILBOX_ITEM_TEXT_CHAR_LIMIT,
        keep=Keep.BOTH,
        where=NOT_RECOVERABLE,
    )
    payload = LongTextMarker(
        long_text=LongTextMarkerBody(
            ref=PythonValueRef(python_value_id=PythonValueId("a" * 64)),
            total_characters=display.total_characters,
            display=display.text,
        )
    ).model_dump(mode="json")

    rendered = render_gist(payload, coordinate=_COORDINATE)
    shown = _omissions("\n".join(rendered.guide))
    assert len(shown) == 1
    assert shown[0].recovery is RecoveryKind.PLACE
    assert shown[0].target == f"{_COORDINATE}.gist"
    assert rendered.line.startswith("gist_excerpt = ")
    assert _excerpt(rendered.line).startswith(body[: MAILBOX_ITEM_TEXT_CHAR_LIMIT // 2])


@pytest.mark.asyncio
async def test_a_folded_index_names_the_document_and_grants_nothing(
    tmp_path: Path,
) -> None:
    root = tmp_path / "memory"
    root.mkdir()
    (root / INDEX_FILE_NAME).write_text(
        "x" * (OBSERVATION_TEXT_CHAR_LIMIT + 40), encoding="utf-8"
    )
    store = AuthorizedMemoryStore(
        root, implementations=builtin_implementations("llm-wiki")
    )
    await store.initialize()

    snapshot = await store.build_context_snapshot()
    shown = _omissions(snapshot.prompt_text)
    assert len(shown) == 1
    assert shown[0].recovery is RecoveryKind.PLACE
    assert shown[0].target == INDEX_FILE_NAME
    assert snapshot.metadata["root_index_shown_whole"] is False
    assert store.shown_root_index_grant() is None


@pytest.mark.asyncio
async def test_a_short_index_still_grants_the_file(tmp_path: Path) -> None:
    root = tmp_path / "memory"
    root.mkdir()
    (root / INDEX_FILE_NAME).write_text("one fact\n", encoding="utf-8")
    store = AuthorizedMemoryStore(
        root, implementations=builtin_implementations("llm-wiki")
    )
    await store.initialize()

    snapshot = await store.build_context_snapshot()
    assert _omissions(snapshot.prompt_text) == ()
    grant = store.shown_root_index_grant()
    assert grant is not None
    assert grant[0].endswith(INDEX_FILE_NAME)


def _show_message(name: str, data: dict[str, object]) -> AgentVisibleMessage:
    return AgentVisibleMessage(
        meta=AgentVisibleMessageMeta(
            message_id=MessageId(f"message-{name}"),
            name=parse_message_name(name),
            at="2026-10-13T00:00:00+00:00",
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("test"),
            ),
            authority=MessageAuthority.RUNTIME,
        ),
        data=data,
    )


def test_a_bare_media_show_over_budget_has_no_omission_line() -> None:
    digest = hashlib.sha256(b"shown media fixture").hexdigest()
    fact = FileShownFact(
        path="/workspace/photo.png",
        filename="photo.png",
        media_type="image/png",
        sha256=digest,
        page=1,
        page_count=1,
        source_path="/workspace/photo.png",
        resource_id=ResourceId(f"fixture:resource:{digest}"),
        resource_path=f"/resources/{digest}",
    )
    projection = FileShownPresentation()(
        Message.model_construct(data=fact), AgentViewContext()
    )
    shown = _show_message(str(FILE_SHOWN), dict(projection.data)).model_copy(
        update={"media": projection.media}
    )
    context = AgentContext.model_construct(
        visible_messages=(
            _show_message("step.report", {"text": "s" * OBSERVATION_TEXT_CHAR_LIMIT}),
            shown,
        )
    )

    rendered = render_observations(context, step_index=StepSeq(1)).text

    assert "# media attached" in rendered
    assert _omissions(rendered) == ()


def test_an_upstream_error_past_the_old_bound_is_masked_and_folded_once() -> None:
    medium = "n" * 3_000
    stated_medium = upstream_error_text(
        body={"message": medium}, text="", error_type="E", credentials=()
    )
    assert stated_medium.message == medium
    medium_gist = render_gist(stated_medium.message, coordinate=_COORDINATE)
    assert medium_gist.line.startswith("gist = ")
    assert _omissions(medium_gist.line) == ()

    whole = f"prefix {_CREDENTIAL} " + ("n" * 10_000)
    stated = upstream_error_text(
        body={"message": whole},
        text="",
        error_type="E",
        credentials=(_CREDENTIAL,),
    )
    masked = whole.replace(_CREDENTIAL, CREDENTIAL_MASK)
    assert stated.message == masked
    assert _CREDENTIAL not in stated.message

    rendered = render_gist(stated.message, coordinate=_COORDINATE)
    shown = _omissions("\n".join(rendered.guide))
    assert len(shown) == 1
    assert shown[0].recovery is RecoveryKind.PLACE
    assert shown[0].target == f"{_COORDINATE}.gist"


@pytest.mark.asyncio
async def test_a_long_completion_cause_is_recoverable_at_its_gist() -> None:
    class _Operations:
        def __init__(self) -> None:
            self.completion = None

        def handle_operation_record(self, operation_id: OperationId) -> SimpleNamespace:
            del operation_id
            return SimpleNamespace(phase=OperationPhase.EXECUTING)

        async def complete_handle_operation(self, completion: object) -> None:
            self.completion = completion

    operations = _Operations()
    settlement = CompletionSettlement(
        operations=operations,
        identity=ShellInvocationIdentity(
            invocation_id="inv-1", command=("printf", "done")
        ),
        operation="shell",
    )
    cause = RuntimeError("c" * 5_000)

    settled = await settlement.settle_failed(OperationId("completion-1"), cause)

    assert settled is True
    assert operations.completion is not None
    summary = operations.completion.error.developer.summary
    assert "c" * 5_000 in summary
    rendered = render_gist(summary, coordinate=_COORDINATE)
    shown = _omissions("\n".join(rendered.guide))
    assert len(shown) == 1
    assert shown[0].target == f"{_COORDINATE}.gist"
    assert shown[0].recovery is RecoveryKind.PLACE


def test_agent_visible_stderr_is_recoverable_at_the_step_stdout_path(
    tmp_path: Path,
) -> None:
    text = "e" * 5_000
    path = folded_stdout_path(tmp_path, 4)
    place = folded_stdout_agent_place(4)

    excerpt = stderr_text(text.encode(), recovery=(path, place))

    assert path.read_text(encoding="utf-8") == text
    assert excerpt.endswith(text[-4_000:])
    shown = _omissions(excerpt)
    assert len(shown) == 1
    assert shown[0].recovery is RecoveryKind.PLACE
    assert shown[0].target == place

    short_path = folded_stdout_path(tmp_path, 5)
    short = stderr_text(b"uv: ok", recovery=(short_path, folded_stdout_agent_place(5)))
    assert short == "uv: ok"
    assert not short_path.exists()
