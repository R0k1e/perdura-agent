"""Type-level contracts for Run, historical Code Resource, and Event source authority.

Every assertion here is about a public, importable type: what an agent can
construct, what the kernel persists, and what no longer exists at all. The
runtime behaviour these types imply is asserted end to end in
``packages/perdura/tests/unit/kernel/job/test_event_core.py``
and ``packages/perdura/tests/integration/runtime/test_event_public_lifecycle.py``.
"""

from __future__ import annotations

import importlib
import importlib.util

import perdura.abi.execution.driver_spec as driver_spec_module
import perdura.abi.plugin.events as events_abi
import pytest
from helpers.python_values import python_value_ref
from hypothesis import given
from hypothesis import strategies as st
from perdura.abi.execution.driver_spec import DriverKind, LlmDriverSpec
from perdura.abi.plugin.events import (
    CodeActionSpec,
    EventActionKind,
    EventSourceKind,
    EventSubscription,
    EventSubscriptionOrigin,
    FileChangeKind,
    FileEventSource,
    MsgActionSpec,
    SpawnActionSpec,
    SubscriptionId,
    TimerAtSource,
    TimerCronSource,
    TimerEverySource,
    TimerScheduleKind,
    WebhookEventSource,
)
from perdura.abi.tool.shell_arguments import ShellSpawnArguments
from perdura.primitive.identities import ContextId
from pydantic import ValidationError

# Every symbol this convergence deletes. A name that still resolves is a
# second authority for knowledge that now has exactly one.
_DELETED_EVENT_ABI_NAMES = (
    "AlwaysEventFilter",
    "CelEventFilter",
    "EventFilterKind",
    "EventFilterSpec",
    "EventSubscriptionSpec",
    "FileWatchSourceSpec",
    # A one-shot relative timer is `TimerEverySource(max_fires=1)`, not a
    # separate type or schedule value any more.
    "TimerAfterSource",
    "TimerAfterSourceSpec",
    "TimerAtSourceSpec",
    "TimerCronSourceSpec",
    "TimerEverySourceSpec",
    "WebhookGenericSourceSpec",
    "WebhookGithubSourceSpec",
    "WebhookProvisioning",
)


# ── what drives a Run has one authority ──────────────────────────────────────


@pytest.mark.parametrize(
    "action",
    [
        MsgActionSpec(text="wake up"),
        CodeActionSpec(
            name="reaction",
            program="result = args",
            arguments_ref=python_value_ref("reaction"),
        ),
        SpawnActionSpec(call=ShellSpawnArguments(command=("printf", "check"))),
    ],
)
def test_a_timer_subscription_retains_its_action(
    action: MsgActionSpec | CodeActionSpec | SpawnActionSpec,
) -> None:
    subscription = EventSubscription(
        subscription_id=SubscriptionId("timer"),
        owner_context_id=ContextId("owner"),
        source=TimerAtSource(fire_at=100),
        filesystem_source=None,
        action=action,
        origin=EventSubscriptionOrigin.AGENT,
    )

    restored = EventSubscription.model_validate_json(subscription.model_dump_json())

    assert restored.action == action


def test_driver_kind_is_the_only_run_provenance_vocabulary() -> None:
    assert set(DriverKind) == {DriverKind.LLM}


def test_code_action_is_a_resource_action_not_a_task_driver() -> None:
    code_action = CodeActionSpec(
        name="code reaction",
        program="value = 1\n",
        arguments_ref=python_value_ref("code-reaction"),
    )

    assert code_action.kind is EventActionKind.CODE
    assert set(CodeActionSpec.model_fields) == {
        "kind",
        "name",
        "program",
        "arguments_ref",
        "arguments_excerpt",
    }


def test_action_argument_excerpt_is_bounded_display_evidence_next_to_the_ref() -> None:
    code_action = CodeActionSpec(
        name="reaction",
        program="result = args",
        arguments_ref=python_value_ref("reaction"),
        arguments_excerpt="{'channel': 'ops'}",
    )
    assert code_action.arguments_excerpt == "{'channel': 'ops'}"
    assert code_action.arguments_ref != code_action.arguments_excerpt


def test_an_empty_inline_body_is_rejected_naming_the_field() -> None:
    with pytest.raises(ValidationError) as rejected:
        CodeActionSpec(
            name="empty",
            program="",
            arguments_ref=python_value_ref("empty-code"),
        )

    assert "program" in str(rejected.value)


# ── the LLM's instruction has one authority ──────────────────────────────────


def test_the_description_lives_on_the_llm_driver() -> None:
    assert "description" in LlmDriverSpec.model_fields


def test_an_llm_driver_requires_the_instruction_it_reads() -> None:
    """`description` is required; validate the untyped empty payload.

    The static constructor cannot express "no arguments" for a required
    field, so this goes through `model_validate` on an empty payload -- the
    same boundary a caller passing an incomplete external payload would
    cross.
    """

    with pytest.raises(ValidationError) as rejected:
        LlmDriverSpec.model_validate({})

    assert "description" in str(rejected.value)


def test_the_llm_driver_retains_the_exact_instruction_it_was_given() -> None:
    driver = LlmDriverSpec(description="Summarise the overnight alerts.")

    assert driver.description == "Summarise the overnight alerts."
    assert driver.model_dump(mode="json")["description"] == (
        "Summarise the overnight alerts."
    )


# ── a timer's repetition is implied by its member ────────────────────────────


@pytest.mark.parametrize("payload", [{"seconds": 1.0}, {"cron_expr": "* * * * *"}])
@pytest.mark.parametrize("bound", [None, 0, -1])
def test_recurring_timer_refuses_a_missing_or_nonpositive_bound(
    payload: dict[str, object], bound: int | None
) -> None:
    member = TimerEverySource if "seconds" in payload else TimerCronSource
    if bound is not None:
        payload = {**payload, "max_fires": bound}
    with pytest.raises(ValidationError):
        member.model_validate(payload)


def test_an_absolute_timer_cannot_also_be_recurring() -> None:
    """None of the recurring-only fields exist on `TimerAtSource`.

    Each is a field only a recurring timer member declares, so this goes
    through `model_validate` on a plain payload rather than the statically
    typed constructor, which cannot express a keyword the type does not
    have.
    """

    with pytest.raises(ValidationError):
        TimerAtSource.model_validate(
            {"fire_at": 4102444800.0, "cron_expr": "0 9 * * 1-5"}
        )
    with pytest.raises(ValidationError):
        TimerAtSource.model_validate({"fire_at": 4102444800.0, "seconds": 60.0})
    with pytest.raises(ValidationError):
        TimerAtSource.model_validate({"fire_at": 4102444800.0, "max_fires": 5})


def test_a_one_shot_relative_timer_is_an_every_source_bounded_at_one_fire() -> None:
    """The durable identity this whole convergence is built on.

    `TimerEverySource(max_fires=1)` is exactly what a one-shot relative timer
    (formerly its own `TimerAfterSource` type) is now built as
    (`TimerAfterSourceTool.__call__`,
    `packages/perdura/src/perdura/plugins/builtin/events/events.py`).
    """

    one_shot = TimerEverySource(seconds=45.0, max_fires=1)

    assert one_shot.kind is EventSourceKind.TIMER
    assert one_shot.schedule is TimerScheduleKind.EVERY
    assert one_shot.max_fires == 1
    assert one_shot.seconds == 45.0


@given(
    fire_at=st.floats(min_value=1.0, max_value=4.0e9, allow_nan=False),
)
def test_an_absolute_timer_retains_every_argument_it_accepts(fire_at: float) -> None:
    source = TimerAtSource(fire_at=fire_at)

    assert source.fire_at == fire_at
    assert source.model_dump(mode="json")["fire_at"] == fire_at


@given(
    seconds=st.floats(min_value=0.001, max_value=1.0e6, allow_nan=False),
    max_fires=st.integers(min_value=1, max_value=1000),
)
def test_an_interval_timer_retains_every_argument_it_accepts(
    seconds: float, max_fires: int
) -> None:
    """Covers the one-shot case too: `max_fires=1` is an ordinary sampled

    value here, not a distinct type any more --
    formerly a separate `test_a_relative_timer_retains_every_argument_it_accepts`
    property test over `TimerAfterSource`, now redundant with this one.
    """

    source = TimerEverySource(seconds=seconds, max_fires=max_fires)

    assert source.seconds == seconds
    assert source.max_fires == max_fires


@given(
    max_fires=st.integers(min_value=1, max_value=1000),
    timezone_name=st.sampled_from(["UTC", "Asia/Tokyo", "America/New_York"]),
)
def test_a_cron_timer_retains_every_argument_it_accepts(
    max_fires: int, timezone_name: str
) -> None:
    source = TimerCronSource(
        cron_expr="0 9 * * 1-5",
        timezone_name=timezone_name,
        max_fires=max_fires,
    )

    assert source.cron_expr == "0 9 * * 1-5"
    assert source.timezone_name == timezone_name
    assert source.max_fires == max_fires


# ── a webhook source is its endpoint ─────────────────────────────────────────


def test_a_webhook_source_owns_only_endpoint_identity_and_ingress_condition() -> None:
    assert set(WebhookEventSource.model_fields) == {
        "kind",
        "endpoint_id",
        "condition",
    }


@pytest.mark.parametrize(
    "discarded_field",
    [
        "managed_endpoint",
        "repo",
        "subscriptions",
        "token",
        "auth_type",
        "secret",
    ],
)
def test_a_webhook_source_rejects_every_argument_nothing_reads(
    discarded_field: str,
) -> None:
    with pytest.raises(ValidationError) as rejected:
        WebhookEventSource(endpoint_id="hook", **{discarded_field: "anything"})

    assert discarded_field in str(rejected.value)


@given(endpoint_id=st.text(min_size=1, max_size=80).filter(lambda item: item.strip()))
def test_a_webhook_source_retains_the_endpoint_it_was_given(endpoint_id: str) -> None:
    source = WebhookEventSource(endpoint_id=endpoint_id)

    assert source.endpoint_id == endpoint_id
    assert source.model_dump(mode="json") == {
        "kind": EventSourceKind.WEBHOOK.value,
        "endpoint_id": endpoint_id,
        "condition": None,
    }


def test_a_file_source_retains_every_argument_it_accepts() -> None:
    source = FileEventSource(
        paths=("watched.txt",),
        changes=(FileChangeKind.MODIFIED,),
        recursive=False,
    )

    assert source.paths == ("watched.txt",)
    assert source.changes == (FileChangeKind.MODIFIED,)
    assert source.recursive is False


# ── nothing translated, nothing filtered, nothing left behind ────────────────


@pytest.mark.parametrize("deleted_name", _DELETED_EVENT_ABI_NAMES)
def test_the_retired_event_declaration_no_longer_exists(deleted_name: str) -> None:
    assert not hasattr(events_abi, deleted_name)
    assert deleted_name not in getattr(events_abi, "__all__", ())


@pytest.mark.parametrize(
    "deleted_tool",
    ["CodeActionBuilderTool", "WebhookGenericSourceTool", "WebhookGithubSourceTool"],
)
def test_the_retired_events_tool_no_longer_exists(deleted_tool: str) -> None:
    events_plugin = importlib.import_module("perdura.plugins.builtin.events.events")

    assert not hasattr(events_plugin, deleted_tool)
    assert deleted_tool not in getattr(events_plugin, "__all__", ())


def test_the_driver_module_names_no_resource_authority() -> None:
    assert not hasattr(driver_spec_module, "PinnedCodeEntry")
    assert not hasattr(driver_spec_module, "PinnedCodeResourceReader")


def test_the_pinned_code_resource_reader_module_is_gone() -> None:
    """The reader is deleted, not left injecting into a driver that ignores it."""

    assert (
        importlib.util.find_spec(
            "perdura.infra.runtime.execution.code_resource_reader",
        )
        is None
    )
