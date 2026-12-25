"""What the settings page shows of a Context's permissions, asked of its rows."""

from typing import cast

import pytest
from helpers.conversation_rows import channel_rows
from helpers.held_contexts import HeldContext
from helpers.plugin_removal import (
    binding,
    dashboard_call,
    held_context,
)
from helpers.settings_rows import SettingsRows
from helpers.work_rows import queued_inference
from perdura.abi.plugin.permission import (
    AllPermissionObjects,
    ChannelPermissionObject,
    ContextPermissionObject,
    ObjectPermissionRule,
    PermissionLevel,
    PermissionRuleLifetime,
    PermissionRuleProvenance,
)
from perdura.app.context_settings_use_cases import (
    ContextSettingsRuntime,
    ContextSettingsUseCases,
)
from perdura.app.settings_use_cases import SettingsConfig, SettingsUseCases
from perdura.kernel.context.now import context_now
from perdura.kernel.context.permissions import HostApprovalGrants
from perdura.kernel.context.rows import CONTEXT
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID
from perdura.primitive.identities import ChannelId, ContextId, InferenceAddress
from returns.result import Failure, Success

pytestmark = pytest.mark.anyio
ROOT, CHILD = ContextId("root"), ContextId("child")


def _use_cases(*contexts: HeldContext) -> ContextSettingsUseCases:
    return ContextSettingsUseCases(
        cast("ContextSettingsRuntime", SettingsRows(*contexts)),
        cast("SettingsConfig", None),
        settings=cast("SettingsUseCases", None),
        approval_grants=HostApprovalGrants(),
    )


def _rule(goal_epoch: int) -> ObjectPermissionRule:
    return ObjectPermissionRule(
        id=f"goal-{goal_epoch}",
        object=ContextPermissionObject(
            instance_id=LOCAL_INSTANCE_ID, context_id=ContextId("target")
        ),
        level=PermissionLevel.READ,
        lifetime=PermissionRuleLifetime.TASK,
        owner_context_id=ROOT,
        goal_epoch=goal_epoch,
        provenance=PermissionRuleProvenance.OPERATOR_EDIT,
    )


async def test_an_inference_shows_the_rules_of_the_goal_it_was_admitted_for() -> None:
    root = held_context(ROOT)
    root.write(
        lambda tx: tx.put(
            tx.context.model_copy(update={"permission_goal_epoch": 1}),
            _rule(0),
            _rule(1),
            queued_inference("turn", context_id=ROOT, permission_goal_epoch=0),
        )
    )
    assert root.ask(lambda rows: len(rows.all(CONTEXT))) == 1
    use_cases = _use_cases(root)

    async def effective(inference: InferenceAddress | None) -> tuple[list[str], bool]:
        shown = await use_cases.permissions(
            dashboard_call("read").call, ROOT, inference
        )
        view = shown.unwrap()
        (scope,) = view.effective_scopes
        return [rule.id for rule in scope.permissions.rules], view.read_only

    assert await effective(None) == (["goal-1"], False)
    assert await effective(InferenceAddress("turn")) == (["goal-0"], True)


async def test_a_rule_can_name_each_context_and_its_open_channels() -> None:
    root = held_context(ROOT, bindings=(binding(),))
    child = held_context(CHILD, parent_context_id=ROOT)
    opened = channel_rows(ChannelId("opened"))
    (closed,) = channel_rows(ChannelId("closed"))
    child.write(
        lambda tx: tx.put(*opened, closed.model_copy(update={"is_open": False}))
    )

    shown = await _use_cases(root, child).permission_objects(
        dashboard_call("read").call, ROOT
    )

    assert isinstance(shown, Success)
    view = shown.unwrap()
    assert view.revision == root.ask(context_now).record.revision
    assert list(view.objects) == [
        AllPermissionObjects(instance_id=LOCAL_INSTANCE_ID),
        ContextPermissionObject(instance_id=LOCAL_INSTANCE_ID, context_id=ROOT),
        ContextPermissionObject(instance_id=LOCAL_INSTANCE_ID, context_id=CHILD),
        ChannelPermissionObject(
            instance_id=LOCAL_INSTANCE_ID,
            context_id=CHILD,
            channel_id=ChannelId("opened"),
        ),
    ]


async def test_only_the_operator_sees_what_a_rule_can_name() -> None:
    call = dashboard_call("read").call.model_copy(update={"principal_id": None})

    shown = await _use_cases(held_context(ROOT)).permission_objects(call, ROOT)

    assert isinstance(shown, Failure)
