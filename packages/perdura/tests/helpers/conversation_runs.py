"""Drive one Context's conversation through its public planes.

A directed message to a Context admits a conversation Run when no live Run
receives it. These helpers post one, wait for the Run it admitted to settle
through committed Context state, and read what that Run recorded through the
Dashboard plane: its Steps in Context order and the recorded prompt of any one
of them.
"""

from __future__ import annotations

from hashlib import sha256

from perdura.abi.notice.agent_context import (
    AgentDataPlaneSection,
    AgentDataPlaneSectionKindValue,
)
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.context.code_run_state import inference_public_id
from perdura.kernel.context.inference_reading import inference_read_facts
from perdura.kernel.context.state import ContextState
from perdura.kernel.legacy.runs import original_invocation
from perdura.kernel.run.models import SETTLED_RUN_PHASES
from perdura.primitive.identities import ContextId, InferenceAddress, RunId, StepId

from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_app import read_test_context_step_context, read_test_run_steps
from helpers.http_sdk_lane_app import LaneHost, headers
from helpers.recorded_step import RecordedStep, RecordedStepPrompt
from helpers.tool_sandbox_lane_support import owned_context_permissions


async def personal_context_id(host: LaneHost) -> str:
    personal = await host.http.get("/ui-api/v1/personal-context")
    assert personal.status_code == 200, personal.text
    return str(personal.json()["context_id"])


async def permitted_personal_context(host: LaneHost) -> str:
    parent_id = await personal_context_id(host)
    permission_path = f"/ui-api/v1/contexts/{parent_id}/permissions"
    current = await host.http.get(permission_path)
    assert current.status_code == 200, current.text
    authorized = await host.http.patch(
        permission_path,
        json={
            "expected_revision": current.json()["revision"],
            "permissions": owned_context_permissions().model_dump(mode="json"),
        },
        headers=headers("typed-child-permissions", "typed-child-permissions"),
    )
    assert authorized.status_code == 200, authorized.text
    return parent_id


async def permitted_workspace_context(host: LaneHost) -> str:
    await permitted_personal_context(host)
    created = await host.http.post(
        "/ui-api/v1/contexts",
        json={"name": "Test workspace"},
        headers=headers("workspace-test", "workspace-test"),
    )
    assert created.status_code == 200, created.text
    return str(created.json()["context_id"])


async def post_directed_message(host: LaneHost, context_id: str, text: str) -> str:
    """Post `text` to the Context's operator Channel and return its Message id."""

    channel = operator_channel_id(ContextId(context_id))
    # The request identity is a digest: a message's own text may hold
    # characters a request id may not.
    key = sha256(text.encode()).hexdigest()[:32]
    posted = await host.http.post(
        f"/api/v1/contexts/{context_id}/channels/{channel}/messages",
        json={"message": text},
        headers=headers(key, key),
    )
    assert posted.status_code == 200, posted.text
    return str(posted.json()["message_id"])


def _originated(snapshot: ContextState, message_id: str) -> InferenceAddress | None:
    for admission in snapshot.code_runs.admissions:
        origin = admission.communication_origin
        if (
            str(admission.origin.input_message_id) == message_id
            or str(admission.request_message_id) == message_id
            or any(str(item) == message_id for item in admission.additional_input_ids)
            or (origin is not None and str(origin.message_id) == message_id)
        ):
            return inference_public_id(admission.origin)
    for run in snapshot.runs:
        invocation = original_invocation(snapshot, run)
        origin = invocation.communication_origin
        if str(invocation.input_message_id) == message_id or (
            origin is not None and str(origin.message_id) == message_id
        ):
            return InferenceAddress(str(run.invocation.run_id))
    return None


def answered(snapshot: ContextState, message_id: str) -> bool:
    """Whether the Run `message_id` admitted has settled."""

    run_id = _originated(snapshot, str(message_id))
    return run_id is not None and any(
        fact.inference_id == run_id and fact.phase in SETTLED_RUN_PHASES
        for fact in inference_read_facts(snapshot)
    )


async def converse(host: LaneHost, context_id: str, text: str) -> str:
    """Post `text`, wait until the Run it admitted settles, and return that Run."""

    message_id = await post_directed_message(host, context_id, text)
    state = await wait_for_context_state(
        host_server_state(host.app),
        context_id=context_id,
        predicate=lambda snapshot: answered(snapshot, message_id),
        what=f"settlement of the Run admitted by {text!r}",
    )
    run_id = _originated(state, message_id)
    assert run_id is not None
    return str(run_id)


async def run_steps(host: LaneHost, context_id: str, run_id: str) -> list[RecordedStep]:
    """The Run's Steps as the Dashboard lists them, in Context order."""

    return await host.read(read_test_run_steps, ContextId(context_id), RunId(run_id))


async def step_full_context(
    host: LaneHost, context_id: str, step_id: StepId
) -> RecordedStepPrompt:
    return await host.read(
        read_test_context_step_context, ContextId(context_id), step_id
    )


async def first_step_full_context(
    host: LaneHost, context_id: str, run_id: str
) -> RecordedStepPrompt:
    first = (await run_steps(host, context_id, run_id))[0]
    return await step_full_context(host, context_id, first.step_id)


def recorded_sections(
    view: RecordedStepPrompt, kind: AgentDataPlaneSectionKindValue
) -> tuple[AgentDataPlaneSection, ...]:
    return tuple(
        section for section in view.data_plane_sections if section.kind == kind
    )


def section_facts(section: AgentDataPlaneSection) -> dict[str, str]:
    """The `# key: value` lines of one runtime-authored section, by key."""

    facts: dict[str, str] = {}
    for line in section.body.splitlines():
        if not line.startswith("# "):
            continue
        key, separator, value = line.removeprefix("# ").partition(": ")
        if separator:
            facts[key] = value
    return facts


__all__ = [
    "converse",
    "first_step_full_context",
    "personal_context_id",
    "post_directed_message",
    "recorded_sections",
    "run_steps",
    "section_facts",
    "step_full_context",
]
