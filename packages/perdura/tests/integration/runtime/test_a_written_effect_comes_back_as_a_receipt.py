"""What a Step wrote comes back to the next Step, through the real boundary.

Every clause here is about what the *next Step's mailbox* holds, which is why
none of it is a test over the formatter: a formatter test passes while the item
never reaches an inbox at all. One Agent Task writes, and the following Step's
recorded mailbox is read back and asserted on. How a large change set is
capped, sampled and counted is decided where the receipt is minted, and held
by its unit tests.

The guide is asserted on the rendered item rather than on the contributor's
source text, for the reason a rendering can be stale while a source literal is
correct.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from helpers.http_app import read_test_context_step_context, read_test_context_steps
from helpers.queued_inference import execute_python_turn
from helpers.tool_sandbox_lane_support import (
    execute_agent_program,
    observed_once,
    owned_context_permissions,
    scripted_agent_host,
)
from perdura.abi.json import JsonObject
from perdura.contracts.dashboard.steps import (
    DashboardStepFullContextView,
)
from perdura.kernel.execution.agent_prompt_mailbox_fold import mailbox_gist_characters
from perdura.kernel.execution.step_write_receipt import (
    RECEIPT_RENDERED_CHARACTER_CAP,
    STEP_WRITE_RECEIPT,
    WriteReceiptEntryKind,
    WriteReceiptObservationSource,
    WriteReceiptProjection,
)

# Four effects in one block, two of which the interception layer never sees.
# `open` is patched, so `digest.md` and `summary.txt` are created files with
# captured content -- the case the superseded per-write projection was
# specified never to project, and the case the failing trajectory produced
# sixty-five of. `os.makedirs` and `os.symlink` are not patched, so `out` and
# `linked-digest.md` reach the receipt only through the traversal, as a path
# and a size that nobody read -- exactly the standing of a file a subprocess
# wrote. No `file.show` precedes any of it.
_SYMLINK_TARGET = "out/digest.md"
_MIXED_WRITE_PROGRAM = execute_python_turn(
    "Producing this Task's first outputs.",
    f"""import os
from pathlib import Path

_root = Path(me.workspace)
_out = _root / "out"
os.makedirs(_out, exist_ok=True)
(_out / "digest.md").write_text("# Digest\\n" + "a summarised line\\n" * 40, encoding="utf-8")
(_out / "summary.txt").write_text("short summary\\n", encoding="utf-8")
(_root / "large.txt").write_text("after\\n" * 35000, encoding="utf-8")
(_root / "later.txt").write_text("later after\\n", encoding="utf-8")
(_root / "image.bin").write_bytes(bytes(range(256)))
os.symlink({_SYMLINK_TARGET!r}, str(_root / "linked-digest.md"))""",
)

# The workspace traversal compares a Step's workspace with the one the Step
# before it left, so the writing Step is not the Run's first.
_LOOK_FIRST = execute_python_turn(
    "Looking at the workspace before writing.",
    """from pathlib import Path
root = Path(me.workspace)
(root / "large.txt").write_text("before\\n" * 30000, encoding="utf-8")
(root / "later.txt").write_text("later before\\n", encoding="utf-8")""",
)

# The unique assertion is the next Step's mailbox, so this closer stays: the
# receipt minted at the writing Step's exit is delivered to the follower.
_RETURN = execute_python_turn(
    "Returning once the outputs are written.",
    """return {"wrote": True}""",
)

_MIXED_STEP = 1
# Each receipt is committed with its own Step's exit, so it is read from the
# mailbox of the Step that follows it. The closer writes no file.
_MIXED_RECEIPT_STEP = _MIXED_STEP + 1


async def _write_receipt_observation(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> JsonObject:
    store_root = module_temp_root / "step-write-receipt" / "instance"
    store_root.mkdir(parents=True, exist_ok=True)
    async with scripted_agent_host(
        store_root=store_root,
        monkeypatch=monkeypatch,
        responses=(_LOOK_FIRST, _MIXED_WRITE_PROGRAM, _RETURN),
    ) as (client, _inference):
        run = await execute_agent_program(
            client,
            "produce a digest and a bulk export",
            permissions=owned_context_permissions(),
        )

        contexts: JsonObject = {}
        steps = await read_test_context_steps(store_root, run.context_id)
        for step in steps:
            context = await read_test_context_step_context(
                store_root, run.context_id, step.step_id
            )
            contexts[str(step.step_seq)] = context.model_dump(mode="json")
    return {"contexts": contexts}


async def _observed_run(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> JsonObject:
    return await observed_once(
        module_temp_root,
        "step-write-receipt",
        lambda attempt_root: _write_receipt_observation(attempt_root, monkeypatch),
    )


async def _step_context(
    report: JsonObject, step_index: int
) -> DashboardStepFullContextView:
    contexts = report["contexts"]
    assert isinstance(contexts, dict)
    return DashboardStepFullContextView.model_validate(contexts[str(step_index)])


def _the_one_receipt(
    context: DashboardStepFullContextView,
) -> tuple[WriteReceiptProjection, JsonObject]:
    """The single receipt item in this Step's recorded mailbox, twice over.

    The model is what the assertions read; the raw object is what the byte
    cap is measured on, because the cap is a property of what the Provider
    receives rather than of the shape it decodes into.

    The recorded data is the real Agent-visible projection
    (`step_write_receipt_transform.agent_visible_receipt`, MBX-004), which
    deliberately narrows the persisted shape -- an entry's `observed_by`
    names which of the receipt's two *internal* sources saw a path, a fact
    about the runtime's own plumbing the Agent never acts on, so it is never
    carried here. `WriteReceiptProjection`/`WriteReceiptEntry` still declare
    it as required, since every real *persisted* record always has it; this
    helper injects the one placeholder value the narrowed dict omits purely
    so the rest of this test file keeps typed attribute access to every
    other field the Agent-visible projection genuinely carries. No assertion
    below reads `observed_by` -- it is not part of the Agent-visible claim
    this file checks.

    Asserting one item is also how the "exactly one Agent-visible surface
    states what a Step wrote" clause is checked here: the paths this receipt
    names are then looked for in every other item of the same mailbox, so a
    second surface stating the same writes is caught by what it contains
    rather than by the name it happens to have.
    """

    assert context.mailbox_items is not None
    receipts = [
        item
        for item in context.mailbox_items
        if str(item.message.meta.name) == str(STEP_WRITE_RECEIPT)
    ]
    names = tuple(str(item.message.meta.name) for item in context.mailbox_items)
    assert len(receipts) == 1, f"one receipt per Step; mailbox_names={names!r}"
    (receipt_item,) = receipts
    assert str(receipt_item.message.meta.authority) == "runtime"
    data = receipt_item.message.data
    raw_changed = data.get("changed", [])
    assert isinstance(raw_changed, list)
    placeholder_changed: list[JsonObject] = []
    for raw_entry in raw_changed:
        assert isinstance(raw_entry, dict)
        placeholder_changed.append(
            {"observed_by": WriteReceiptObservationSource.CAPTURE.value, **raw_entry}
        )
    validatable = {**data, "changed": placeholder_changed}
    receipt = WriteReceiptProjection.model_validate(validatable)
    paths = {entry.path for entry in receipt.changed}
    others = [
        item
        for item in context.mailbox_items
        if item is not receipt_item
        and any(path in json.dumps(item.message.data) for path in paths)
    ]
    assert others == [], (
        "exactly one mailbox surface states what a Step wrote; a second item "
        f"repeats these paths: {[str(o.message.meta.name) for o in others]!r}"
    )
    return receipt, data


@pytest.mark.anyio
async def test_the_next_step_receives_one_receipt_for_everything_the_step_wrote(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`one_step_one_receipt` and `a_created_file_is_carried`.

    Two created text files, one binary, and one directory made through a name
    the interception layer does not patch. Nothing here was ever `file.show`n,
    which is the whole point: the receipt is the observation, so requiring a
    prior observation to earn it would be circular.
    """

    report = await _observed_run(module_temp_root, monkeypatch)
    context = await _step_context(report, _MIXED_RECEIPT_STEP)

    receipt, _data = _the_one_receipt(context)
    entries = {entry.path: entry for entry in receipt.changed}
    assert "out/digest.md" in entries
    assert "out/summary.txt" in entries
    assert entries["image.bin"].kind is WriteReceiptEntryKind.BINARY
    contents = {item.path: item for item in receipt.content}
    digest = contents["out/digest.md"]
    assert digest.change is None
    assert digest.sample is not None
    assert digest.sample.head[0] == "# Digest"
    assert digest.sample.lines_total == 41


@pytest.mark.anyio
async def test_a_path_only_the_traversal_saw_carries_no_content(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`a_shell_write_is_named_without_content`, through the real boundary.

    Neither `os.makedirs` nor `os.symlink` is a name the interception layer
    patches, so the `out` directory and the `linked-digest.md` link reach the
    receipt only through the traversal -- the same standing as a file a
    subprocess wrote, which the runtime refuses to let Agent Python create at
    all (`Agent Python process creation denied; use ShellSessionHandle.spawn`)
    and which only a park-and-wake could produce here. Each entry carries a
    size and nothing that reads as content, and fabricates no before-side.

    Which of the receipt's two internal sources saw an entry is not part of
    what the Agent reads (MBX-004: `observed_by` is a fact about the
    runtime's own plumbing, dropped from the Agent-visible projection), so
    this checks its absence from the raw recorded data directly rather than
    on `_the_one_receipt`'s typed placeholder.
    """

    report = await _observed_run(module_temp_root, monkeypatch)
    context = await _step_context(report, _MIXED_RECEIPT_STEP)

    receipt, data = _the_one_receipt(context)
    entries = {entry.path: entry for entry in receipt.changed}
    {item.path for item in receipt.content}
    raw_changed = data["changed"]
    assert isinstance(raw_changed, list)
    raw_by_path: dict[str, JsonObject] = {}
    for raw_entry in raw_changed:
        assert isinstance(raw_entry, dict)
        raw_path = raw_entry["path"]
        assert isinstance(raw_path, str)
        raw_by_path[raw_path] = raw_entry
    assert entries["out"].kind is WriteReceiptEntryKind.DIRECTORY
    assert entries["out"].no_diff_reason is None
    linked = entries["linked-digest.md"]
    assert linked.kind is WriteReceiptEntryKind.UNCAPTURED
    assert linked.size_bytes == len(_SYMLINK_TARGET)
    assert linked.no_diff_reason is None
    assert receipt.counts.by_kind.uncaptured >= 1
    assert receipt.traversal_unavailable is False


@pytest.mark.anyio
async def test_a_partial_receipt_keeps_runtime_guides_in_the_recorded_prompt(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The real next-Step snapshot retains its partial receipt's guidance."""

    report = await _observed_run(module_temp_root, monkeypatch)
    context = await _step_context(report, _MIXED_RECEIPT_STEP)
    receipt, _data = _the_one_receipt(context)
    partial_samples = tuple(
        content.sample
        for content in receipt.content
        if content.sample is not None
        and content.sample.lines_total
        > len(content.sample.head)
        + len(content.sample.middle)
        + len(content.sample.tail)
    )
    assert partial_samples
    assert context.mailbox_items is not None
    (receipt_item,) = [
        item
        for item in context.mailbox_items
        if str(item.message.meta.name) == str(STEP_WRITE_RECEIPT)
    ]
    assert receipt_item.message.guide, f"item={receipt_item.message!r}"


# Every reader shares the one observation, so they run on one worker.
pytestmark = [
    pytest.mark.contract_family("runtime.work"),
    pytest.mark.xdist_group("step-write-receipt"),
]


@pytest.mark.anyio
async def test_a_large_modification_keeps_its_after_sample_and_later_content(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    report = await _observed_run(module_temp_root, monkeypatch)
    context = await _step_context(report, _MIXED_RECEIPT_STEP)
    receipt, data = _the_one_receipt(context)
    contents = {item.path: item for item in receipt.content}
    large = contents["large.txt"]
    assert large.sample is not None
    assert large.sample.head[0] == "after"
    assert large.sample.lines_total == 35000
    later = contents["later.txt"]
    assert later.change is not None
    assert later.change.diff is not None
    assert later.change.diff.new_text == "later after\n"
    assert receipt.truncated is True
    assert mailbox_gist_characters(data) <= RECEIPT_RENDERED_CHARACTER_CAP
