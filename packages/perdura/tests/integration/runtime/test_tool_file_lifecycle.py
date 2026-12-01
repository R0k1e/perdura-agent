"""Public file-watch source behavior observed from Agent programs.

Scenario: TOOL-FILE-002-WATCH-PATH-REJECTION.

`file.replace()`/`file.read()` are deleted: a narrow-edit tool is no longer the
recorded write path, ordinary Python I/O is. The public file-edit-and-show
lifecycle this scenario used to cover through `file.replace()` now duplicates
`test_public_run_records_successful_file_tool_outcomes` in
`test_event_driven_tool_execution.py`, which exercises the same open()-write
/ plain-Python-edit / `show()` / durable-persistence contract end to
end. What remains uniquely here is `events.source.file.watch()`'s rejection
of an invalid subscription path, unrelated to `file.replace`/`file.read` and
not covered by the watch-lifecycle scenarios in
`test_task_event_public_lifecycle.py` and
`test_event_source_action_convergence.py` (both exercise only well-formed
paths), and the show and grounded-write scenarios below.

Every scenario uses its own current filesystem ownership, so all are Runs on
one Host, each in its own Context, observed once; each test reads its facet.
"""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest
from helpers.grounded_work_prelude import (
    GROUNDED_WORK_PRELUDE_STEPS,
    grounded_programs,
)
from helpers.http_app import read_test_context_step_context, read_test_context_steps
from helpers.json_narrowing import as_list
from helpers.queued_inference import (
    ExecutePythonTurn,
    execute_python_turn,
    written_report_return,
)
from helpers.raster_fixtures import solid_png
from helpers.tool_sandbox_lane_support import (
    execute_agent_program,
    json_field,
    observed_once,
    owned_context_permissions,
    read_written_json_object,
    scripted_agent_host,
)
from perdura.abi.json import JsonObject
from perdura.abi.plugin.file_shown import FILE_SHOWN
from perdura.contracts.dashboard.steps import (
    DashboardMailboxItemView,
    DashboardPromptRole,
    DashboardRunStepView,
    DashboardStepFullContextView,
)
from perdura.primitive.identities import ContextId

# One show() crossing: text, workdir image, json, explicit json mime, and raw
# media bytes. The next Step's rendered Provider prompt is the observation.
_SHOWN_MEDIA_BYTES = solid_png(30, 30, 200)
_WORKDIR_IMAGE_BYTES = solid_png(200, 30, 30)
_WORKDIR_IMAGE_SHA256 = hashlib.sha256(_WORKDIR_IMAGE_BYTES).hexdigest()
_WORKDIR_JSON_TEXT = '{"hello": "world"}\n'

_SHOW_VISIBILITY_PROGRAM = execute_python_turn(
    "Showing text, a workdir image, json, and raw media bytes.",
    f"""from pathlib import Path

_notes_path = Path(me.workspace) / "notes.txt"
with open(_notes_path, "w", encoding="utf-8") as _stream:
    _stream.write("alpha gamma\\n")
del _stream
_photo_path = Path(me.workspace) / "photo.png"
with open(_photo_path, "wb") as _stream:
    _stream.write({_WORKDIR_IMAGE_BYTES!r})
del _stream
_data_path = Path(me.workspace) / "data.json"
with open(_data_path, "w", encoding="utf-8") as _stream:
    _stream.write({_WORKDIR_JSON_TEXT!r})
del _stream
await show(path=str(_notes_path))
await show(path=str(_photo_path))
await show(path=str(_data_path))
await show(path=str(_data_path), mime="application/json", offset=1, limit=200)
await show({_SHOWN_MEDIA_BYTES!r}, mime="image/png")
_photo_path.unlink()""",
)

_CLOSE_THEN_RETURN_TRUE = execute_python_turn(
    "Closing the commitment this scenario opened.",
    """await scenario_work.cancel()
return True""",
)


def _media_blocks(step_context) -> list[dict[str, object]]:
    return [
        block
        for message in step_context.full_context
        if not isinstance(message.content, str)
        for block in message.content
        if isinstance(block, dict) and block.get("type") == "media_ref"
    ]


def _turn_text(content: str | tuple[object, ...]) -> str:
    if isinstance(content, str):
        return content
    texts: list[str] = []
    for block in content:
        if isinstance(block, dict) and block.get("type") == "text":
            text = block.get("text")
            if isinstance(text, str) and text:
                texts.append(text)
    return "\n".join(texts)


def _non_assistant_text(step_context) -> str:
    return "\n".join(
        _turn_text(message.content)
        for message in step_context.full_context
        if message.role is not DashboardPromptRole.ASSISTANT
    )


@pytest.mark.xdist_group("file-lifecycle")
@pytest.mark.anyio
async def test_showing_a_workdir_image_reaches_the_rendered_provider_prompt_as_media(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    observed = await _observed(module_temp_root, monkeypatch, "show")
    step_context = _step_context(observed, GROUNDED_WORK_PRELUDE_STEPS + 1)
    photo_blocks = [
        block
        for block in _media_blocks(step_context)
        if block.get("filename") == "photo.png"
    ]
    assert len(photo_blocks) == 1
    block = photo_blocks[0]
    assert block["sha256"] == _WORKDIR_IMAGE_SHA256
    assert block["media_type"] == "image/png"
    assert block["resource_id"]
    assert Path(str(block["path"])).read_bytes() == _WORKDIR_IMAGE_BYTES
    removed_source = Path(str(block["source_path"]))
    assert removed_source.is_file() is False, observed["steps"]


@pytest.mark.xdist_group("file-lifecycle")
@pytest.mark.anyio
async def test_showing_a_workdir_json_file_reaches_the_rendered_provider_prompt_as_text(
    module_temp_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    step_context = _step_context(
        await _observed(module_temp_root, monkeypatch, "show"),
        GROUNDED_WORK_PRELUDE_STEPS + 1,
    )
    assert [
        block
        for block in _media_blocks(step_context)
        if block.get("filename") == "data.json"
    ] == []
    text_content = _non_assistant_text(step_context)
    assert "hello" in text_content
    assert "world" in text_content


@pytest.mark.xdist_group("file-lifecycle")
@pytest.mark.anyio
async def test_shown_text_reaches_the_rendered_provider_prompt(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    step_context = _step_context(
        await _observed(module_temp_root, monkeypatch, "show"),
        GROUNDED_WORK_PRELUDE_STEPS + 1,
    )
    text_content = _non_assistant_text(step_context)
    assert "alpha gamma" in text_content


_WATCH_PATH_PROGRAM = execute_python_turn(
    "Executing the requested step.",
    """subscriptions_before = await events.list_subscriptions()
try:
    source = events.source.file.watch("./inbox")
    invalid_path_collection = {
        "rejected": False,
        "paths": [str(item) for item in source.paths],
    }
except BaseException as exc:
    invalid_path_collection = {
        "rejected": True,
        "type": type(exc).__name__,
        "message": str(exc)[:200],
    }
subscriptions_after = await events.list_subscriptions()
subscription_count_before = str(len(subscriptions_before))
subscription_count_after = str(len(subscriptions_after))
report = {
    "invalid_path_collection": invalid_path_collection,
    "subscription_count_before": subscription_count_before,
    "subscription_count_after": subscription_count_after,
}
"""
    + written_report_return(),
)


@pytest.mark.xdist_group("file-lifecycle")
@pytest.mark.anyio
async def test_invalid_path_collection_fails_without_partial_mutation(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    report = json_field(
        await _observed(module_temp_root, monkeypatch, "watch"),
        "report",
        context="file watch",
    )

    invalid = json_field(report, "invalid_path_collection", context="file watch")
    assert invalid["rejected"] is True
    assert report["subscription_count_after"] == report["subscription_count_before"]


# ── Grounded-write gate ──

_GROUNDED_WRITE_SETUP_PROGRAM = execute_python_turn(
    "Executing the requested step.",
    """import posix
from pathlib import Path

_grounded_path = Path(me.workspace) / "grounded.txt"
_ungrounded_path = Path(me.workspace) / "ungrounded.txt"
with open(_grounded_path, "w", encoding="utf-8") as _stream:
    _stream.write("grounded v1\\n")
del _stream
_descriptor = posix.open(
    _ungrounded_path, posix.O_WRONLY | posix.O_CREAT | posix.O_TRUNC, 0o644
)
posix.write(_descriptor, b"ungrounded v1\\n")
posix.close(_descriptor)
await show(path=str(_grounded_path))""",
)

_GROUNDED_WRITE_EDIT_PROGRAM = execute_python_turn(
    "Executing the requested step.",
    """from pathlib import Path

_grounded_path = Path(me.workspace) / "grounded.txt"
with open(_grounded_path, "w", encoding="utf-8") as _stream:
    _stream.write("grounded v2\\n")
del _stream""",
)

_UNGROUNDED_WRITE_PROGRAM = execute_python_turn(
    "Executing the requested step.",
    """from pathlib import Path

_ungrounded_path = Path(me.workspace) / "ungrounded.txt"
with open(_ungrounded_path, "w", encoding="utf-8") as _stream:
    _stream.write("ungrounded v2\\n")
del _stream""",
)


@pytest.mark.xdist_group("file-lifecycle")
@pytest.mark.anyio
async def test_grounded_write_gate_fails_the_ungrounded_step_and_the_task_recovers(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """GROUNDED-WRITE-SCENARIO-001/002/003 through a real four-Step Task.

    The four Steps follow `GROUNDED_WORK_PRELUDE`, which observes one input
    and opens the WorkItem every workspace write in this scenario now
    requires; the indices below are stated relative to it rather than
    restated as literals, so this scenario keeps saying what it always said.

    Setup creates the grounded file (before_status ABSENT, exempt -- GROUNDED-
    WRITE-SCENARIO-003) and file.shows it. A `posix` call, a name the
    interception layer does not patch, creates the other file, so the Task's own recorded writes never saw it: it exists but was
    neither created by a recorded write nor shown. (A file the Task itself
    creates stays grounded; that is the next scenario.) The edit Step edits the
    shown path with nothing intervening: grounded and completes
    (SCENARIO-001). The ungrounded Step edits the *other* path, which is
    never file.shown anywhere in the Task. The Python patch rejects that write
    before opening the file, so the Step fails at the Agent-code boundary and
    the Task continues. The recovery Step sees the failure and completes the
    Task successfully, proving the denial is recoverable and did not mutate
    the target.

    """
    steps_by_index = _steps_by_index(
        await _observed(module_temp_root, monkeypatch, "grounding")
    )
    setup = GROUNDED_WORK_PRELUDE_STEPS
    assert steps_by_index[setup].status.lower() != "failed", steps_by_index[setup].error
    assert steps_by_index[setup + 1].status.lower() != "failed"
    ungrounded = steps_by_index[setup + 2]
    assert ungrounded.status.lower() == "failed"
    assert ungrounded.error is not None
    assert steps_by_index[setup + 3].status.lower() != "failed"


_CREATED_FILE_SETUP_PROGRAM = execute_python_turn(
    "Creating a deliverable and the file it will be replaced from.",
    """from pathlib import Path

_created_path = Path(me.workspace) / "created.png"
_source_path = Path(me.workspace) / "replacement.png"
with open(_created_path, "wb") as _stream:
    _stream.write(b"first render, never shown")
with open(_source_path, "wb") as _stream:
    _stream.write(b"second render")
del _stream""",
)

_CREATED_FILE_REPLACE_AND_REMOVE_PROGRAM = execute_python_turn(
    "Replacing the file this Task created, then removing it.",
    """import os
import shutil
from pathlib import Path

_created_path = Path(me.workspace) / "created.png"
_source_path = Path(me.workspace) / "replacement.png"
shutil.copyfile(_source_path, _created_path)
os.remove(_created_path)""",
)


@pytest.mark.xdist_group("file-lifecycle")
@pytest.mark.anyio
async def test_a_file_the_task_created_can_be_replaced_and_removed_in_a_later_step(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A Task-owned create of an absent path grounds that path's write chain.

    Step N creates a file that never existed (no `show`); Step N+1 overwrites
    and removes it. Both mutations are allowed because the file still holds
    exactly what this Task wrote. Observed bug: both were refused with
    "grounded write denied before mutation".
    """
    steps_by_index = _steps_by_index(
        await _observed(module_temp_root, monkeypatch, "created")
    )
    setup = GROUNDED_WORK_PRELUDE_STEPS
    assert steps_by_index[setup].status.lower() != "failed", steps_by_index[setup].error
    replace = steps_by_index[setup + 1]
    assert replace.status.lower() != "failed", replace.error


_DIRECTORY_SHOW_PROGRAM = execute_python_turn(
    "Listing one directory.",
    """import json
import posix
from pathlib import Path

directory = Path(me.workspace) / "laws"
(directory / "nested").mkdir(parents=True)
(directory / "nested" / "deep.txt").write_text("hidden\\n", encoding="utf-8")
note = directory / "note.txt"
descriptor = posix.open(
    str(note), posix.O_WRONLY | posix.O_CREAT | posix.O_TRUNC, 0o644
)
posix.write(descriptor, b"statute\\n")
posix.close(descriptor)
shown = await show(path=str(directory))
report = {
    "type": shown["type"],
    "media_type": shown["media_type"],
    "text": shown["text"],
}
(Path(me.agentdir) / f"step-report-{me.step}.json").write_text(
    json.dumps(report), encoding="utf-8"
)""",
)

_UNGROUNDED_CHILD_WRITE_PROGRAM = execute_python_turn(
    "Writing the file inside the listed directory.",
    """from pathlib import Path

note = Path(me.workspace) / "laws" / "note.txt"
with open(note, "w", encoding="utf-8") as stream:
    stream.write("edited\\n")
""",
)

_SHOW_CHILD_PROGRAM = execute_python_turn(
    "Showing the child file.",
    """from pathlib import Path

note = Path(me.workspace) / "laws" / "note.txt"
await show(path=str(note))""",
)

_WRITE_SHOWN_CHILD_PROGRAM = execute_python_turn(
    "Writing the child file after it was shown.",
    """from pathlib import Path

note = Path(me.workspace) / "laws" / "note.txt"
with open(note, "w", encoding="utf-8") as stream:
    stream.write("edited\\n")
""",
)


def _shown_rows(
    mailbox: tuple[DashboardMailboxItemView, ...],
    *,
    suffix: str,
) -> list[JsonObject]:
    """Shown-fact payloads whose path ends with ``suffix``."""

    rows: list[JsonObject] = []
    for item in mailbox:
        if str(item.message.meta.name) != str(FILE_SHOWN):
            continue
        path = item.message.data.get("path")
        if isinstance(path, str) and path.endswith(suffix):
            rows.append(item.message.data)
    return rows


def _shown_paths(
    mailbox: tuple[DashboardMailboxItemView, ...],
    *,
    suffix: str,
) -> list[str]:
    return [
        path
        for row in _shown_rows(mailbox, suffix=suffix)
        if isinstance(path := row.get("path"), str)
    ]


def _shown_facts_for_show_call(
    step: DashboardRunStepView,
    mailbox: tuple[DashboardMailboxItemView, ...],
) -> list[JsonObject]:
    """FILE_SHOWN payloads committed by this step's one show call.

    Every committed id must resolve in the mailbox. An unresolved id would
    hide a shown fact that the join did not read.
    """

    by_id = {item.message.meta.message_id: item.message for item in mailbox}
    show_calls = [call for call in step.tool_calls if call.name == "show"]
    assert [call.name for call in show_calls] == ["show"]
    resolved: list[JsonObject] = []
    for message_id in show_calls[0].committed_message_ids:
        message = by_id[message_id]
        if message.meta.name == FILE_SHOWN:
            resolved.append(message.data)
    return resolved


@pytest.mark.xdist_group("file-lifecycle")
@pytest.mark.anyio
async def test_a_directory_show_lists_one_level_and_does_not_ground_a_child(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Show of a directory lists one level and leaves a child ungrounded."""

    observed = await _observed(module_temp_root, monkeypatch, "directory")
    setup = GROUNDED_WORK_PRELUDE_STEPS
    report = json_field(observed, "report", context="directory listing")
    assert report["type"] == "text"
    assert report["media_type"] == "inode/directory"
    assert report["text"] == "nested directory\nnote.txt file 8"

    steps_by_index = _steps_by_index(observed)
    listed = steps_by_index[setup]
    assert listed.status.lower() != "failed", listed.error
    denied = steps_by_index[setup + 1]
    assert denied.status.lower() == "failed"
    assert denied.error is not None
    shown_child = steps_by_index[setup + 2]
    assert shown_child.status.lower() != "failed", shown_child.error
    written = steps_by_index[setup + 3]
    assert written.status.lower() != "failed", written.error

    denied_context = _step_context(observed, setup + 1)
    denied_mailbox = denied_context.mailbox_items or ()
    directory_facts = _shown_facts_for_show_call(listed, denied_mailbox)
    assert directory_facts == []
    assert _shown_paths(denied_mailbox, suffix="/laws") == []

    # The page text of a file show is the next step's rendered observation,
    # the same delivery the other show tests in this file read. The mailbox
    # gist keeps the path and drops the page.
    written_context = _step_context(observed, setup + 3)
    assert "statute" in _non_assistant_text(written_context)


pytestmark = pytest.mark.contract_family("runtime.files")


_PAGED_SETUP_PROGRAM = execute_python_turn(
    "Show the first observation pages.",
    r"""import posix
source = "one\ntwo\nthird"
fd = posix.open("paged.txt", posix.O_WRONLY | posix.O_CREAT, 0o644)
posix.write(fd, source.encode())
posix.close(fd)
await show(path="paged.txt", limit=6)
await show(source, limit=6)
""",
)

_PAGED_EDIT_PROGRAM = execute_python_turn(
    "Use the observed file and continue the value page.",
    r"""with open("paged.txt", "w") as stream:
    stream.write("replacement\n")
await show(source, offset=4, limit=100)
await show(path="paged.txt", limit=100)
""",
)

_PAGED_FINISH_PROGRAM = execute_python_turn(
    "Return after the observations.", "return 'done'"
)

# Each scenario's Steps and task, in the order its Run takes them on the
# shared Host. All of them run under `_SCRIPTED_TOOL_PERMISSIONS`.
_FILE_LIFECYCLE_SCENARIOS: dict[str, tuple[tuple[ExecutePythonTurn, ...], str]] = {
    "show": (
        grounded_programs(_SHOW_VISIBILITY_PROGRAM, _CLOSE_THEN_RETURN_TRUE),
        "show text, image, and json",
    ),
    "watch": ((_WATCH_PATH_PROGRAM,), "reject an invalid watch path"),
    "grounding": (
        grounded_programs(
            _GROUNDED_WRITE_SETUP_PROGRAM,
            _GROUNDED_WRITE_EDIT_PROGRAM,
            _UNGROUNDED_WRITE_PROGRAM,
            _CLOSE_THEN_RETURN_TRUE,
        ),
        "exercise the grounded-write gate",
    ),
    "created": (
        grounded_programs(
            _CREATED_FILE_SETUP_PROGRAM,
            _CREATED_FILE_REPLACE_AND_REMOVE_PROGRAM,
            _CLOSE_THEN_RETURN_TRUE,
        ),
        "replace a file the Task created",
    ),
    "directory": (
        grounded_programs(
            _DIRECTORY_SHOW_PROGRAM,
            _UNGROUNDED_CHILD_WRITE_PROGRAM,
            _SHOW_CHILD_PROGRAM,
            _WRITE_SHOWN_CHILD_PROGRAM,
            _CLOSE_THEN_RETURN_TRUE,
        ),
        "list a directory",
    ),
    "paged": (
        (_PAGED_SETUP_PROGRAM, _PAGED_EDIT_PROGRAM, _PAGED_FINISH_PROGRAM),
        "show pages and ground a full-file write",
    ),
}

# The Step whose recorded prompt each scenario's test reads, by index.
_READ_CONTEXTS: dict[str, tuple[int, ...]] = {
    "show": (GROUNDED_WORK_PRELUDE_STEPS + 1,),
    "directory": (GROUNDED_WORK_PRELUDE_STEPS + 1, GROUNDED_WORK_PRELUDE_STEPS + 3),
    "paged": (1,),
}

# The Step whose written report each scenario's test reads, by index.
_READ_REPORTS: dict[str, int] = {"watch": 0, "directory": GROUNDED_WORK_PRELUDE_STEPS}


async def _file_lifecycle_observation(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> JsonObject:
    """Every scenario's recorded Steps, prompts and report, from one Host."""

    store_root = module_temp_root / "file-lifecycle" / "instance"
    store_root.mkdir(parents=True, exist_ok=True)
    async with scripted_agent_host(
        store_root=store_root,
        monkeypatch=monkeypatch,
        responses=tuple(
            program
            for programs, _task in _FILE_LIFECYCLE_SCENARIOS.values()
            for program in programs
        ),
    ) as (client, _inference):
        observed: JsonObject = {}
        for scenario, (_programs, task) in _FILE_LIFECYCLE_SCENARIOS.items():
            run = await execute_agent_program(
                client, task, permissions=owned_context_permissions()
            )
            context_id = ContextId(run.context_id)
            steps = await read_test_context_steps(store_root, context_id)
            facet: JsonObject = {
                "steps": [step.model_dump(mode="json") for step in steps]
            }
            contexts: JsonObject = {}
            for index in _READ_CONTEXTS.get(scenario, ()):
                read = await read_test_context_step_context(
                    store_root, context_id, steps[index].step_id
                )
                contexts[str(index)] = read.model_dump(mode="json")
            facet["contexts"] = contexts
            if scenario in _READ_REPORTS:
                facet["report"] = await read_written_json_object(
                    store_root,
                    context_id,
                    context=f"file lifecycle {scenario} report",
                    step_index=_READ_REPORTS[scenario],
                )
            observed[scenario] = facet
        return observed


async def _observed(
    module_temp_root: Path, monkeypatch: pytest.MonkeyPatch, scenario: str
) -> JsonObject:
    observed = await observed_once(
        module_temp_root,
        "file-lifecycle",
        lambda attempt_root: _file_lifecycle_observation(attempt_root, monkeypatch),
    )
    return json_field(observed, scenario, context="file lifecycle scenarios")


def _steps_by_index(facet: JsonObject) -> dict[int, DashboardRunStepView]:
    steps = [
        DashboardRunStepView.model_validate(step)
        for step in as_list(facet["steps"], description="recorded steps")
    ]
    return {step.step_seq: step for step in steps}


def _step_context(facet: JsonObject, index: int) -> DashboardStepFullContextView:
    contexts = json_field(facet, "contexts", context="recorded prompts")
    return DashboardStepFullContextView.model_validate(contexts[str(index)])


@pytest.mark.xdist_group("file-lifecycle")
@pytest.mark.anyio
async def test_truncated_show_pages_continue_exactly_and_still_ground_a_write(
    module_temp_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    observed = await _observed(module_temp_root, monkeypatch, "paged")

    steps_by_index = _steps_by_index(observed)
    assert [steps_by_index[index].status for index in sorted(steps_by_index)] == [
        "completed",
        "completed",
        "completed",
    ]
    first_text = _non_assistant_text(_step_context(observed, 1))
    assert first_text.count("offset 0-4 of 13") == 2
    assert first_text.count("one\n") >= 2
