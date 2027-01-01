"""The request an Inference sends is laid out from the rows of its Context."""

import json
from pathlib import Path
from unittest.mock import Mock

import pytest
from helpers.conversation_rows import channel_rows, post
from helpers.lived_context import LivedContext, open_lived_context
from perdura.abi.notice.agent_context import (
    AgentCapability,
    AgentCapabilityMember,
    AgentCapabilityMemberKind,
    AgentDataPlane,
    AgentDataPlaneContext,
    AgentDataPlaneContribution,
    SectionPlacement,
    TimezonePolicy,
)
from perdura.abi.plugin.endpoint import context_endpoint_id, dashboard_endpoint_id
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.communication.message_commands import POST_MESSAGE
from perdura.kernel.context.code_run_state import InferenceAdmission, InferenceExecution
from perdura.kernel.context.configuration_rows import kept_configuration
from perdura.kernel.context.maintenance_rows import retirement
from perdura.kernel.context.rows import CODE_RUN_RECORD, MESSAGE
from perdura.kernel.context.section_rows import sections_head
from perdura.kernel.execution.inference_prompt import (
    InferenceFacts,
    RenderedInference,
    render_inference_prompt,
)
from perdura.primitive.identities import ChannelId, MessageId


async def _rendered(
    context: LivedContext, admission: InferenceAdmission, **asked: object
) -> RenderedInference:
    def render(rows):
        return render_inference_prompt(
            rows,
            InferenceExecution(
                admission=admission,
                configuration=kept_configuration(rows, admission.configuration_ref),
            ),
            admission.origin,
            **asked,
        )

    return await context.store.read(render)


def _volatile(rendered: RenderedInference) -> str:
    segments = rendered.snapshot.context_segments
    assert segments is not None
    return segments.volatile


def _tail(rendered: RenderedInference) -> str:
    segments = rendered.snapshot.context_segments
    assert segments is not None
    return "".join(map(str, segments.tail))


def _input(rendered: RenderedInference) -> dict[str, object]:
    line = _volatile(rendered).split("[Input]\n", 1)[1].splitlines()[0]
    return json.loads(line)


async def test_a_persons_message_stands_in_the_tail_and_is_named_as_input(
    tmp_path: Path,
) -> None:
    context = await open_lived_context(tmp_path / "context.db")
    try:
        message = await context.hears("What is six times seven?")
        rendered = await _rendered(context, await context.answers(message))
        assert _input(rendered)["message_id"] == str(message)
        assert "What is six times seven?" in _tail(rendered)
    finally:
        await context.close()


async def test_code_that_ran_on_is_the_input_of_the_next_inference(
    tmp_path: Path,
) -> None:
    context = await open_lived_context(tmp_path / "context.db")
    try:
        first = await context.answers(await context.hears("Count the files"))
        claim = await context.runs("r_count", first, code="print(42)")
        await context.concludes(first, turn=1)
        await context.ends(claim)
        record = await context.store.read(
            lambda rows: rows.get(CODE_RUN_RECORD, "r_count")
        )
        assert record is not None and record.settled_message_id is not None
        wake = record.settled_message_id
        following = await context.goes_on(wake)
        named = _input(await _rendered(context, following))
        assert named["code_run_settled"] == "r_count"
    finally:
        await context.close()


async def test_the_oldest_of_the_tail_is_left_out_only_over_the_input_limit(
    tmp_path: Path,
) -> None:
    context = await open_lived_context(tmp_path / "context.db")
    try:
        for number in range(20):
            await context.hears(f"note {number} " + "x" * 90)
        last = await context.hears("Which note came first?")
        admission = await context.answers(last)
        whole = await _rendered(context, admission)
        size = sum(len(str(m.content)) for m in whole.snapshot.provider_messages) - 1000
        cut = await _rendered(context, admission, budget_chars=size)
        assert cut.omitted == ()
        cut = await _rendered(context, admission, window_chars=size)
        assert whole.omitted == ()
        assert cut.omitted
        assert cut.sending.whole_chars <= whole.sending.whole_chars
        assert (_tail(cut) + "\n" + _volatile(cut)).splitlines().count(
            "Which note came first?"
        ) == 1
        assert "note 0 x" in _tail(whole)
        assert "note 0 x" not in _tail(cut)
    finally:
        await context.close()


async def test_a_changed_handle_is_named_under_its_module(tmp_path: Path) -> None:
    context = await open_lived_context(tmp_path / "context.db")
    try:
        admission = await context.answers(await context.hears("Read the catalog"))

        def facts(method: str) -> InferenceFacts:
            return InferenceFacts(
                capabilities=tuple(
                    AgentCapability(
                        kind="module",
                        name=module,
                        description=module,
                        members=(
                            AgentCapabilityMember(
                                kind=AgentCapabilityMemberKind.HANDLE,
                                name="RecordHandle",
                                members=(
                                    AgentCapabilityMember(
                                        kind=AgentCapabilityMemberKind.METHOD,
                                        name=action,
                                    ),
                                ),
                            ),
                        ),
                    )
                    for module, action in (("ledger", method), ("archive", "retrieve"))
                )
            )

        original = await _rendered(context, admission, facts=facts("read"))
        await context.store.step(
            lambda tx: tx.put(
                sections_head(tx).model_copy(update={"prefix": original.sending.prefix})
            )
        )
        changed = await _rendered(context, admission, facts=facts("reconcile"))
        assert "reconcile" in _tail(changed)
        assert "retrieve" not in _tail(changed)
    finally:
        await context.close()


@pytest.mark.parametrize("second_owner", ["one", "two"])
async def test_two_contributions_with_the_same_title(
    tmp_path: Path, second_owner: str
) -> None:
    context = await open_lived_context(tmp_path / "context.db")
    try:
        admission = await context.answers(await context.hears("Read the rules"))

        def facts(first: str) -> InferenceFacts:
            return InferenceFacts(
                plane=AgentDataPlane(
                    context=AgentDataPlaneContext(
                        context_id=context.store.context_id, instructions="Read"
                    ),
                    skills=(),
                    timezone_policy=TimezonePolicy(),
                    contributions=tuple(
                        AgentDataPlaneContribution(
                            kind="rules", title="Rules", owner=owner, body=body
                        )
                        for owner, body in (
                            ("one", first),
                            (second_owner, "Second rule"),
                        )
                    ),
                )
            )

        original = await _rendered(context, admission, facts=facts("First rule"))
        await context.store.step(
            lambda tx: tx.put(
                sections_head(tx).model_copy(update={"prefix": original.sending.prefix})
            )
        )
        changed = await _rendered(context, admission, facts=facts("Revised first rule"))
        assert "Revised first rule" in _tail(changed)
        assert ("Second rule" in _tail(changed)) == (second_owner == "one")
    finally:
        await context.close()


async def test_retirement_reads_only_candidate_messages(tmp_path: Path) -> None:
    context = await open_lived_context(tmp_path / "context.db")
    try:
        await context.hears("Keep this")

        def check(rows):
            observed = Mock(wraps=rows)
            retirement(observed, sections_head(rows))
            assert MESSAGE not in [call.args[0] for call in observed.all.call_args_list]

        await context.store.read(check)
    finally:
        await context.close()


async def test_claimed_messages_outside_the_shown_tail(tmp_path: Path) -> None:
    context = await open_lived_context(tmp_path / "context.db")
    try:
        first = await context.hears("One claim")
        second = await context.hears("Another claim")
        admission = await context.answers(second, claims=(first,))
        shown = await _rendered(context, admission)
        cut = await _rendered(context, admission, window_chars=1)
        assert cut.sending.whole_chars <= shown.sending.whole_chars
        assert str(first) in _volatile(cut) and str(second) in _volatile(cut)
        assert len(cut.omitted) == 1 and cut.omitted[0] in _tail(cut)
        for text in ("One claim", "Another claim"):
            assert (_tail(shown) + "\n" + _volatile(shown)).splitlines().count(
                text
            ) == 1
        assert "Another claim" in _tail(cut)
    finally:
        await context.close()


async def test_claims_returning_to_the_first_channel_name_it(tmp_path: Path) -> None:
    context = await open_lived_context(tmp_path / "context.db")
    try:
        own = context.store.context_id
        a, b = operator_channel_id(own), ChannelId("another")
        person = dashboard_endpoint_id(own)
        await context.store.step(
            lambda tx: tx.put(*channel_rows(b, context_endpoint_id(own), person))
        )
        first = await context.hears("First")
        await context.happens(
            POST_MESSAGE, post("Second", sender=person, channel_id=b, at=context.time)
        )
        third = await context.hears("Third")
        admission = await context.answers(first, claims=(MessageId("Second"), third))
        current = _input(await _rendered(context, admission))
        assert [item.get("channel_id") for item in (current, *current["claimed"])] == [
            a,
            b,
            a,
        ]
    finally:
        await context.close()


async def test_state_contributions_change_with_their_own_section(
    tmp_path: Path,
) -> None:
    context = await open_lived_context(tmp_path / "context.db")
    try:
        admission = await context.answers(await context.hears("Read the notes"))

        async def render(*bodies: str) -> RenderedInference:
            facts = InferenceFacts(
                plane=AgentDataPlane(
                    context=AgentDataPlaneContext(
                        context_id=context.store.context_id, instructions="Read"
                    ),
                    skills=(),
                    timezone_policy=TimezonePolicy(),
                    contributions=tuple(
                        AgentDataPlaneContribution(
                            kind=kind,
                            title=title,
                            owner="notes",
                            body=body,
                            placement=SectionPlacement.STATE,
                        )
                        for (kind, title), body in zip(
                            (
                                ("memory_index", "Memory Index"),
                                ("inventory", "Inventory"),
                            ),
                            bodies,
                            strict=False,
                        )
                    ),
                )
            )
            return await _rendered(context, admission, facts=facts)

        first = await render("First note", "Unchanged inventory")
        assert "First note" in _tail(first)
        assert "Unchanged inventory" in _tail(first)
        await context.store.step(
            lambda tx: tx.put(
                sections_head(tx).model_copy(update={"prefix": first.sending.prefix})
            )
        )
        same = await render("First note", "Unchanged inventory")
        assert _tail(same) == _tail(first)
        assert "First note" not in _volatile(same)
        changed = await render("Second note", "Unchanged inventory")
        assert _tail(changed).startswith(_tail(first))
        assert "Second note" in _tail(changed)
        assert _tail(changed).count("Unchanged inventory") == 1
        assert "Inventory" in _tail(await render("Second note")).partition("update]")[2]
        assert "withdrawn" in _tail(await render("Second note"))
    finally:
        await context.close()
