"""Public Context creation traverses native owners and SQLite receipts."""

from json import dumps
from shutil import copytree

import pytest
from helpers.builtin_plugins import builtin_plugin_package_snapshot
from helpers.context_plugin_services import _call
from helpers.native_external_runs import native_external_runs
from perdura.abi.context import ContextControlAction
from perdura.abi.execution.context import ExecutionSettings
from perdura.abi.execution.context_creation import (
    ContextCreationIMProfile,
    InitialChannelHistoryMessage,
    InitialChannelHistoryRole,
)
from perdura.abi.execution.filesystem_identity import FilesystemNamespace
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.app.application_boundary import IdempotencyConflictBoundaryError
from perdura.contracts.public.context_creation import (
    ContextCreateRequest,
    ContextCreateSpec,
)
from perdura.infra.persistence.context.layout import context_filesystem_roots
from perdura.infra.plugin.run_bound_capabilities import RunBoundCapabilities
from perdura.infra.runtime.run_opening_facts import FilesystemRunOpeningFacts
from perdura.kernel.communication.models import MessageAddressing
from perdura.kernel.context.filesystem import build_context_filesystem_projection
from perdura.kernel.context.settings_commands import (
    CHANGE_CONTEXT_SETTINGS,
    ChangeContextSettings,
)
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import derive_intent_digest
from perdura.kernel.operation.deadline import create_local_deadline
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    MessageId,
    ModelId,
    OccurredAt,
    RuntimeComponentId,
)
from returns.result import Failure

pytestmark = [
    pytest.mark.contract_family("runtime.execution"),
    # This Actor/API composition never launches the product Host or a Step.
    pytest.mark.no_dashboard_release_input,
]


@pytest.mark.anyio
@pytest.mark.parametrize("priority", [0, -1, -3, True, "2", 2.0, 7])
async def test_public_creation_refuses_execution_priority_before_any_owner_append(
    tmp_path, priority: int | float | str
):
    async with native_external_runs(tmp_path) as opened:
        before_instance = opened.instance.state
        before_contexts = {
            entry.intent.context_id: await opened.contexts.snapshot(
                entry.intent.context_id
            )
            for entry in before_instance.contexts.entries
        }
        response = await opened.client.post(
            "/api/v1/contexts",
            headers={"Idempotency-Key": "priority-validation"},
            json={
                "goal": "Preserve strict public priority",
                "spec": {
                    "model_id": "model",
                    "mcp_servers": [],
                    "priority": priority,
                },
            },
        )
        assert response.status_code == 422, response.text
        assert response.json()["detail"][0]["loc"] == ["body", "spec", "priority"]
        assert opened.instance.state == before_instance
        assert {
            owner: await opened.contexts.snapshot(owner) for owner in before_contexts
        } == before_contexts
        valid_request = ContextCreateRequest(
            goal="Preserve strict public priority",
            spec=ContextCreateSpec(model_id=ModelId("model"), mcp_servers=()),
        )
        accepted = await opened.client.post(
            "/api/v1/contexts",
            headers={"Idempotency-Key": "priority-validation"},
            json=valid_request.model_dump(mode="json"),
        )
        assert accepted.status_code == 200, accepted.text
        started = accepted.json()
        owner = ContextId(started["context_id"])
        state = await opened.contexts.snapshot(owner)
        assert state.record.goal == valid_request.goal
        assert set(started) == {"context_id", "channel_id", "message_cursor"}
        committed_instance = opened.instance.state
        replay = await opened.client.post(
            "/api/v1/contexts",
            headers={"Idempotency-Key": "priority-validation"},
            json=valid_request.model_dump(mode="json"),
        )
        assert replay.status_code == 200, replay.text
        assert replay.json() == started
        assert opened.instance.state == committed_instance
        assert await opened.contexts.snapshot(owner) == state


@pytest.mark.anyio
async def test_exact_package_presentations_survive_binding_run_admission_and_recovery(
    tmp_path,
):
    package = next(
        item
        for item in builtin_plugin_package_snapshot()
        if item.manifest.name == "llm-wiki"
    )
    source = tmp_path / "declared-wiki"
    copytree(package.root, source)
    request = ContextCreateRequest(
        goal="Use the declared memory package",
        spec=ContextCreateSpec(
            model_id=ModelId("model"), mcp_servers=(), plugins=(source,)
        ),
    )
    async with native_external_runs(tmp_path) as opened:
        response = await opened.client.post(
            "/api/v1/contexts",
            headers={"Idempotency-Key": "wiki-publication"},
            json=request.model_dump(mode="json"),
        )
        assert response.status_code == 200, response.text
        started = response.json()
        owner = ContextId(started["context_id"])
        committed = await opened.contexts.snapshot(owner)
        assert committed.runs == ()
        binding = committed.record.declarations.plugin_bindings[0]
        assert binding is not None
        assert tuple(
            (pin.name, pin.version, pin.content_digest)
            for pin in committed.definition_pins
        ) == ((binding.name, binding.version, binding.content_digest),)
    async with native_external_runs(tmp_path, recover=True) as reopened:
        assert await reopened.contexts.snapshot(owner) == committed
        replay = await reopened.client.post(
            "/api/v1/contexts",
            headers={"Idempotency-Key": "wiki-publication"},
            json=request.model_dump(mode="json"),
        )
        assert replay.status_code == 200, replay.text
        assert replay.json() == started
        assert await reopened.contexts.snapshot(owner) == committed


@pytest.mark.anyio
async def test_public_run_start_crosses_application_native_owners_and_sqlite(tmp_path):
    request = ContextCreateRequest(
        args={"topic": "native"},
        goal="Perform the work",
        spec=ContextCreateSpec(
            model_id=ModelId("model"),
            mcp_servers=(),
        ),
    )
    async with native_external_runs(tmp_path) as opened:
        response = await opened.client.post(
            "/api/v1/contexts",
            headers={"Idempotency-Key": "public-native"},
            json=request.model_dump(mode="json"),
        )
        assert response.status_code == 200, response.text
        started = response.json()
        state = await opened.contexts.snapshot(ContextId(started["context_id"]))
        assert state.record.parent_context_id == ContextId("personal")
        assert state.runs == ()
        assert state.record.declarations.settings.default_model_id == ModelId("model")
        assert state.communication.messages == ()
        assert state.record.goal == request.goal
        assert state.record.goal_signature.arguments is not None
        before = (opened.instance.state, state)
        replay = await opened.client.post(
            "/api/v1/contexts",
            headers={"Idempotency-Key": "public-native"},
            json=request.model_dump(mode="json"),
        )
        assert replay.status_code == 200, replay.text
        assert replay.json() == started
        assert opened.instance.state == before[0]
        assert await opened.contexts.snapshot(state.record.context_id) == before[1]


@pytest.mark.anyio
async def test_same_request_reordered_args_retry_after_blob_write_before_admission(
    tmp_path,
):
    first_request = ContextCreateRequest(
        args={"first": 1, "nested": {"a": 2, "b": 3}},
        goal="Resume",
        spec=ContextCreateSpec(
            model_id=ModelId("model"),
            mcp_servers=(),
        ),
    )
    retry_request = first_request.model_copy(
        update={"args": {"nested": {"b": 3, "a": 2}, "first": 1}}
    )
    async with native_external_runs(
        tmp_path, interrupt_before_activation=True
    ) as opened:
        first = await opened.client.post(
            "/api/v1/contexts",
            headers={"Idempotency-Key": "interrupted-args"},
            json=first_request.model_dump(mode="json"),
        )
        assert first.status_code == 503, first.text
        child_entry = next(
            entry
            for entry in opened.instance.state.contexts.entries
            if entry.intent.parent_context_id == ContextId("personal")
        )
        child = await opened.contexts.snapshot(child_entry.intent.context_id)
        assert child.runs == ()
        assert child.record.creation_message_id is None
        retry = await opened.client.post(
            "/api/v1/contexts",
            headers={"Idempotency-Key": "interrupted-args"},
            json=retry_request.model_dump(mode="json"),
        )
        assert retry.status_code == 200, retry.text
        admitted = await opened.contexts.snapshot(child_entry.intent.context_id)
        assert admitted.record.creation_message_id is not None
        assert admitted.runs == ()
        assert admitted.communication.messages == ()
        assert (
            admitted.record.goal_signature.arguments
            == child.record.goal_signature.arguments
        )


@pytest.mark.anyio
async def test_full_external_request_commits_one_atomic_conversation_admission(
    tmp_path,
):
    skill = tmp_path / "declared-skill"
    skill.mkdir()
    (skill / "SKILL.md").write_text(
        "---\nname: review\ndescription: Review the result.\n---\nReview the result.\n"
    )
    reference = tmp_path / "reference"
    reference.mkdir()
    request = ContextCreateRequest.model_validate(
        {
            "goal": "Deliver a review",
            "args": {"topic": "native", "options": {"depth": 2}},
            "spec": {
                "model_id": "model",
                "mcp_servers": [],
                "name": "External context",
                "plugins": [str(skill)],
                "skill_eager_activation": ["review"],
                "initial_messages": [
                    {"content": "First directed input"},
                    {"content": "Second directed input"},
                ],
                "initial_channel_history": [
                    {"role": "user", "content": "Earlier question"},
                    {"role": "assistant", "content": "Earlier answer"},
                ],
            },
        }
    )
    async with native_external_runs(tmp_path) as opened:
        parent_before = await opened.contexts.snapshot(ContextId("personal"))
        response = await opened.client.post(
            "/api/v1/contexts",
            headers={"Idempotency-Key": "full-native"},
            json=request.model_dump(mode="json"),
        )
        assert response.status_code == 200, response.text
        state = await opened.contexts.snapshot(ContextId(response.json()["context_id"]))
        assert state.runs == ()
        assert state.record.title == request.spec.name
        assert state.record.goal == request.goal
        assert tuple(pin.name for pin in state.record.creation_skills) == ("review",)
        assert len(state.record.declarations.plugin_bindings) == 1
        ambient = tuple(
            message
            for message in state.communication.messages
            if message.addressing is MessageAddressing.AMBIENT
        )
        directed = tuple(
            message
            for message in state.communication.messages
            if message.addressing is MessageAddressing.DIRECTED
        )
        assert tuple(message.content.text for message in ambient) == (
            "Earlier question",
            "Earlier answer",
        )
        assert tuple(message.content.text for message in directed) == (
            "First directed input",
            "Second directed input",
        )
        assert {item.message_id for item in state.conversation_inputs} == {
            message.message_id for message in directed
        }
        assert all(item.assigned_run_id is None for item in state.conversation_inputs)
        retained = next(
            entry.intent
            for entry in opened.instance.state.contexts.entries
            if entry.intent.context_id == state.record.context_id
        )
        expected_digest = derive_intent_digest(
            "public.context.create.request",
            dumps(
                {"request": request.model_dump(mode="json"), "im_profile": None},
                sort_keys=True,
                separators=(",", ":"),
            ),
        )
        assert retained.source_request_digest == expected_digest
        receipt_ids = set()
        for label in ("history", "message:0", "message:1", "activate"):
            receipt = await opened.contexts.read_command_receipt(
                state.record.context_id,
                CommandId(
                    derive_intent_digest(
                        "context.creation.operator", str(retained.operation_id), label
                    )
                ),
            )
            assert receipt is not None
            receipt_ids.update(receipt.receipt.message_ids)
        assert state.record.creation_message_id in receipt_ids
        assert {
            message.message_id for message in state.communication.messages
        } <= receipt_ids
        assert await opened.contexts.snapshot(ContextId("personal")) == parent_before
        before = (opened.instance.state, state)
        replay = await opened.client.post(
            "/api/v1/contexts",
            headers={"Idempotency-Key": "full-native"},
            json=request.model_dump(mode="json"),
        )
        assert replay.status_code == 200, replay.text
        assert replay.json() == response.json()
        assert opened.instance.state == before[0]
        assert await opened.contexts.snapshot(state.record.context_id) == before[1]


@pytest.mark.anyio
@pytest.mark.parametrize("changed", ["args", "task", "history", "im"])
async def test_retained_request_refuses_changed_input_before_bootstrap_effects(
    tmp_path, changed
):
    request = ContextCreateRequest(
        args={"topic": "first"},
        goal="Original",
        spec=ContextCreateSpec(
            model_id=ModelId("model"),
            mcp_servers=(),
        ),
    )
    async with native_external_runs(
        tmp_path, interrupt_before_activation=True
    ) as opened:
        first = await opened.client.post(
            "/api/v1/contexts",
            headers={"Idempotency-Key": "stable"},
            json=request.model_dump(mode="json"),
        )
        assert first.status_code == 503, first.text
        owner = next(
            entry.intent.context_id
            for entry in opened.instance.state.contexts.entries
            if entry.intent.parent_context_id == ContextId("personal")
        )
        before = (opened.instance.state, await opened.contexts.snapshot(owner))
        changed_request = request
        profile = None
        if changed == "args":
            changed_request = request.model_copy(
                update={"args": {"topic": "different"}}
            )
        elif changed == "goal":
            changed_request = request.model_copy(update={"goal": "Different"})
        elif changed == "history":
            changed_request = request.model_copy(
                update={
                    "spec": request.spec.model_copy(
                        update={
                            "initial_channel_history": (
                                InitialChannelHistoryMessage(
                                    role=InitialChannelHistoryRole.USER,
                                    content="Different history",
                                ),
                            )
                        }
                    )
                }
            )
        else:
            profile = ContextCreationIMProfile(
                platform="telegram", fields={"token": "never-written"}
            )
        result = await opened.services.context_creation.create(
            _call("stable"),
            changed_request,
            im_profile=profile,
        )
        assert isinstance(result, Failure)
        assert isinstance(result.failure(), IdempotencyConflictBoundaryError)
        assert opened.instance.state == before[0]
        assert await opened.contexts.snapshot(owner) == before[1]


@pytest.mark.anyio
async def test_completed_external_admission_recovers_and_replays_same_sqlite_facts(
    tmp_path,
):
    skill = tmp_path / "recovered-skill"
    skill.mkdir()
    (skill / "SKILL.md").write_text(
        "---\nname: review\ndescription: Review.\n---\nReview.\n"
    )
    request = ContextCreateRequest(
        goal="Recover",
        spec=ContextCreateSpec(
            model_id=ModelId("model"),
            mcp_servers=(),
            plugins=(skill,),
            skill_eager_activation=("review",),
        ),
    )
    async with native_external_runs(tmp_path) as opened:
        first = await opened.client.post(
            "/api/v1/contexts",
            headers={"Idempotency-Key": "recovered"},
            json=request.model_dump(mode="json"),
        )
        assert first.status_code == 200, first.text
        started = first.json()
        owner = ContextId(started["context_id"])
        committed = (opened.instance.state, await opened.contexts.snapshot(owner))
        assert tuple(pin.name for pin in committed[1].record.creation_skills) == (
            "review",
        )
    async with native_external_runs(tmp_path, recover=True) as reopened:
        assert reopened.instance.state == committed[0]
        assert await reopened.contexts.snapshot(owner) == committed[1]
        retry = await reopened.client.post(
            "/api/v1/contexts",
            headers={"Idempotency-Key": "recovered"},
            json=request.model_dump(mode="json"),
        )
        assert retry.status_code == 200, retry.text
        assert retry.json() == started
        assert reopened.instance.state == committed[0]
        assert await reopened.contexts.snapshot(owner) == committed[1]


def _source():
    return RuntimeMessageSource(
        kind=MessageSourceKind.RUNTIME,
        content_authority=MessageAuthority.RUNTIME,
        component_id=RuntimeComponentId("integration:external-runs"),
    )


@pytest.mark.anyio
async def test_interrupted_request_resumes_original_intent_after_parent_revision_changes(
    tmp_path,
):
    request = ContextCreateRequest(
        goal="Resume",
        spec=ContextCreateSpec(model_id=ModelId("explicit-model"), mcp_servers=()),
    )
    async with native_external_runs(
        tmp_path, interrupt_before_activation=True
    ) as opened:
        first = await opened.client.post(
            "/api/v1/contexts",
            headers={"Idempotency-Key": "parent-change"},
            json=request.model_dump(mode="json"),
        )
        assert first.status_code == 503, first.text
        retained = next(
            entry.intent
            for entry in opened.instance.state.contexts.entries
            if entry.intent.parent_context_id == ContextId("personal")
        )
        parent = await opened.contexts.snapshot(ContextId("personal"))
        await opened.commands.submit(
            ContextId("personal"),
            Command(
                command_id=CommandId("parent-settings"),
                name=CHANGE_CONTEXT_SETTINGS,
                data=ChangeContextSettings(
                    context_id=parent.record.context_id,
                    expected_revision=parent.record.revision,
                    settings=ExecutionSettings(
                        default_model_id=ModelId("parent-changed-model")
                    ),
                    message_id=MessageId("parent-settings"),
                    occurred_at=OccurredAt(5),
                    source=_source(),
                ),
            ),
            deadline=create_local_deadline(5),
        )
        retry = await opened.client.post(
            "/api/v1/contexts",
            headers={"Idempotency-Key": "parent-change"},
            json=request.model_dump(mode="json"),
        )
        assert retry.status_code == 200, retry.text
        child = await opened.contexts.snapshot(retained.context_id)
        assert (
            await opened.contexts.snapshot(ContextId("personal"))
        ).record.revision == parent.record.revision + 1
        assert child.record.declarations.settings.default_model_id == ModelId(
            "explicit-model"
        )
        assert (
            next(
                entry.intent
                for entry in opened.instance.state.contexts.entries
                if entry.intent.context_id == retained.context_id
            )
            == retained
        )


@pytest.mark.anyio
async def test_public_context_cancel_preserves_other_contexts_and_replays_its_revision(
    tmp_path,
):
    request = ContextCreateRequest(
        goal="Root", spec=ContextCreateSpec(model_id=ModelId("model"), mcp_servers=())
    )
    async with native_external_runs(tmp_path) as opened:
        created = []
        for key in ("cancel-root", "independent"):
            response = await opened.client.post(
                "/api/v1/contexts",
                headers={"Idempotency-Key": key},
                json=request.model_dump(mode="json"),
            )
            assert response.status_code == 200, response.text
            owner = ContextId(response.json()["context_id"])
            await opened.conversation.dispatch_pending_context_conversation(owner)
            created.append(owner)
        owner, sibling = created
        before_owner = await opened.contexts.snapshot(owner)
        before_sibling = await opened.contexts.snapshot(sibling)
        (execution,) = before_owner.runs
        payload = {"expected_revision": before_owner.record.control_revision}
        cancelled = await opened.client.post(
            f"/api/v1/contexts/{owner}:cancel",
            headers={"Idempotency-Key": "cancel-context"},
            json=payload,
        )
        assert cancelled.status_code == 200, cancelled.text
        after = await opened.contexts.snapshot(owner)
        assert after.record.control_action is ContextControlAction.CANCEL
        assert after.record.control_execution_id == execution.invocation.run_id
        assert after.runs == before_owner.runs
        assert after.record.goal == before_owner.record.goal
        assert after.record.goal_signature == before_owner.record.goal_signature
        assert after.communication.messages == before_owner.communication.messages
        assert await opened.contexts.snapshot(sibling) == before_sibling
        replay = await opened.client.post(
            f"/api/v1/contexts/{owner}:cancel",
            headers={"Idempotency-Key": "cancel-context"},
            json=payload,
        )
        assert replay.status_code == 200, replay.text
        assert replay.json() == cancelled.json()
        assert await opened.contexts.snapshot(owner) == after
        stale = await opened.client.post(
            f"/api/v1/contexts/{owner}:cancel",
            headers={"Idempotency-Key": "stale-control"},
            json=payload,
        )
        assert stale.status_code == 409, stale.text
        assert await opened.contexts.snapshot(owner) == after
        assert await opened.contexts.snapshot(sibling) == before_sibling


@pytest.mark.anyio
async def test_skill_only_public_run_opening_facts_do_not_require_mcp(tmp_path):
    source = tmp_path / "skill-package"
    skill = source / "skills" / "public-skill" / "SKILL.md"
    skill.parent.mkdir(parents=True)
    (source / "plugin.json").write_text(
        dumps(
            {
                "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
                "name": "public-skills",
                "version": "1.0.0",
                "description": "Skills without an MCP provider.",
                "extensions": {"dev.perdura": {"abi": 1}},
            }
        )
    )
    skill.write_text(
        "---\nname: public-skill\ndescription: Public skill.\n---\nSkill body.\n"
    )
    request = ContextCreateRequest(
        goal="List the available skill",
        spec=ContextCreateSpec(
            model_id=ModelId("model"),
            mcp_servers=(),
            plugins=(source,),
        ),
    )
    async with native_external_runs(tmp_path) as opened:
        response = await opened.client.post(
            "/api/v1/contexts",
            headers={"Idempotency-Key": "skill-only-opening"},
            json=request.model_dump(mode="json"),
        )
        assert response.status_code == 200, response.text
        owner = ContextId(response.json()["context_id"])
        state = await opened.contexts.snapshot(owner)
        await opened.conversation.dispatch_pending_context_conversation(owner)
        state = await opened.contexts.snapshot(owner)
        (run,) = state.runs
        assert tuple(
            str(item.binding.name)
            for item in run.configuration.plugins
            if item.binding is not None
        ) == ("public-skills",)
        capabilities = RunBoundCapabilities(
            use_cases=opened.bootstrap.plugins,
            runtime=opened.instance,
            configurations=opened.configurations,
            secret_backend=opened.secret_backend,
            plugin_data_root=lambda selected, name: tmp_path
            / "plugin-data"
            / str(name),
        )
        facts = await FilesystemRunOpeningFacts(capabilities=capabilities)(
            run=run,
            goal_signature=state.record.goal_signature,
            filesystem=build_context_filesystem_projection(
                context_id=owner,
                run_id=run.invocation.run_id,
                roots=context_filesystem_roots(tmp_path, owner),
                user_root=(context_filesystem_roots(tmp_path, owner)).workspace,
                user_namespace=FilesystemNamespace.TASK,
                user_owner_context_id=owner,
            ),
        )
        assert tuple(item.name for item in facts.capabilities.skills) == (
            "public-skill",
        )
        assert facts.capabilities.mcp_servers == ()
        assert await opened.contexts.snapshot(owner) == state
