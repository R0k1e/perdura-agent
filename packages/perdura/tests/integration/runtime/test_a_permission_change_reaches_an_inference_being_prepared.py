"""A permission changed while an inference is prepared does not fail it.

The person's change commits after the Host dispatched the inference and before
it reads what the Agent may do. The test holds the Host at that point, so the
order does not depend on how fast either one runs.
"""

from pathlib import Path

import pytest
from helpers.context_view import view_context
from helpers.conversation_runs import (
    personal_context_id,
    post_directed_message,
)
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.queued_inference import scripted_inference
from helpers.tool_sandbox_lane_support import patch_context_permission_rules
from perdura.abi.plugin.ownership import IMProfileOwner
from perdura.abi.plugin.permission import (
    ObjectPermissionRuleDraft,
    PermissionRuleLifetime,
    PermissionRulesDraft,
    WebhookEndpointPermissionObject,
)
from perdura.bootstrap.context_inference_facts import ContextInferenceFacts
from perdura.kernel.context.code_run_state import InferenceExecution, InferencePhase
from perdura.kernel.execution.inference_prompt import InferenceFacts
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID
from perdura.primitive.identities import ContextId, MessageId, OccurredAt
from perdura.sdk._generated.models import OwnerScopeKind, PermissionLevel

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.execution")]


def _webhook_rule(context_id: ContextId) -> PermissionRulesDraft:
    """A permission the Context did not declare when the inference was sent."""

    return PermissionRulesDraft(
        rules=[
            ObjectPermissionRuleDraft(
                object=WebhookEndpointPermissionObject(
                    instance_id=str(LOCAL_INSTANCE_ID),
                    owner=IMProfileOwner(
                        scope=OwnerScopeKind.CONTEXT, owner_id=str(context_id)
                    ),
                    endpoint_identity="added-while-prepared",
                ),
                level=PermissionLevel.READ_WRITE,
                lifetime=PermissionRuleLifetime.TASK,
            ),
        ]
    )


async def test_an_inference_reads_the_permissions_changed_while_it_was_prepared(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gather = ContextInferenceFacts.__call__
    declared: list[bool] = []

    async with scripted_inference(tmp_path, monkeypatch, ("Hello.",)):
        async with open_lane_host(tmp_path) as host:

            async def change_then_gather(
                self: ContextInferenceFacts,
                context_id: ContextId,
                inference: InferenceExecution,
                input_message_id: MessageId,
                *,
                anchor: MessageId | None,
                maintenance: bool,
                now: OccurredAt,
            ) -> InferenceFacts:
                if not declared:
                    before = await view_context(self.runtime.contexts, context_id)
                    await patch_context_permission_rules(
                        host.http,
                        str(context_id),
                        _webhook_rule(context_id),
                        idempotency_key="permission-changed-while-prepared",
                    )
                    current = await view_context(self.runtime.contexts, context_id)
                    declared.append(
                        current.record.declarations != before.record.declarations
                    )
                return await gather(
                    self,
                    context_id,
                    inference,
                    input_message_id,
                    anchor=anchor,
                    maintenance=maintenance,
                    now=now,
                )

            monkeypatch.setattr(ContextInferenceFacts, "__call__", change_then_gather)
            context = await personal_context_id(host)
            await post_directed_message(host, context, "Hello")
            ended = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context,
                predicate=lambda state: any(
                    admission.lifecycle is not None
                    and admission.lifecycle.settled_at is not None
                    for admission in state.inferences
                ),
                what="the inference to end",
            )
    assert declared == [True]
    (admission,) = ended.inferences
    assert admission.lifecycle is not None
    assert admission.lifecycle.phase is InferencePhase.SUCCEEDED, admission.lifecycle
