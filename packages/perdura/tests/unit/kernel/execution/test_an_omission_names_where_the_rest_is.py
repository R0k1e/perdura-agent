"""Agent-visible omissions name where the rest is.

Each test reads a cut through `read_omission` and states what the Agent or the value
store can recover.
"""

from __future__ import annotations

import ast
from pathlib import Path
from types import SimpleNamespace

import pytest
from helpers.authorized_memory_store import AuthorizedMemoryStore
from helpers.builtin_plugins import builtin_implementations
from perdura.abi.execution.long_text import (
    parse_long_text_marker,
)
from perdura.abi.execution.syscall import OperationOutcome, OperationPhase
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_name import parse_message_name
from perdura.abi.notice.message_transform import (
    AgentVisibleMessage,
    AgentVisibleMessageMeta,
)
from perdura.abi.plugin.upstream_error import CREDENTIAL_MASK, upstream_error_text
from perdura.abi.tool.handle_ready import ShellInvocationIdentity
from perdura.infra.runtime.execution.long_text_spill import spill_json_value
from perdura.infra.runtime.python_value_repository import (
    FilesystemPythonValueRepository,
)
from perdura.plugins.builtin.llm_wiki.store import INDEX_FILE_NAME
from perdura.plugins.tool.handle_completion_tasks import CompletionSettlement
from perdura.primitive.identities import (
    MessageId,
    OccurredAt,
    OperationId,
    RuntimeComponentId,
)
from perdura.primitive.text import (
    OBSERVATION_TEXT_CHAR_LIMIT,
    RecoveryKind,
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


def test_a_spilled_long_string_names_its_value_and_keeps_the_body(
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


def test_an_upstream_error_past_the_old_bound_is_masked_whole() -> None:
    medium = "n" * 3_000
    stated_medium = upstream_error_text(
        body={"message": medium}, text="", error_type="E", credentials=()
    )
    assert stated_medium.message == medium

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


@pytest.mark.asyncio
async def test_a_long_completion_cause_is_recorded_whole() -> None:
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

    settled = await settlement.settle_unrecorded(OperationId("completion-1"), cause)

    assert settled is True
    assert operations.completion is not None
    summary = operations.completion.error.developer.summary
    assert "c" * 5_000 in summary
    # The work had ended when its result was lost, so nobody may call it failed.
    assert operations.completion.status is OperationOutcome.OUTCOME_UNKNOWN
    sentence = operations.completion.error.agent_sentence
    assert "may or may not have taken effect" in sentence
