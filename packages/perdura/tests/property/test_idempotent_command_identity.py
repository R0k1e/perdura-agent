from __future__ import annotations

from hypothesis import given
from hypothesis import strategies as st
from perdura.kernel.messaging.idempotency import (
    derive_downstream_command_id,
    derive_ingress_command_id,
    derive_job_id,
    derive_message_id,
)
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import CommandName

_keys = st.text(
    alphabet=st.characters(min_codepoint=33, max_codepoint=126),
    min_size=1,
    max_size=128,
)


@given(key=_keys)
def test_one_create_intent_derives_the_same_complete_identity_chain(key: str) -> None:
    typed_key = IdempotencyKey(key)
    provision_name = CommandName("instance.provision_job")
    open_name = CommandName("job.open")
    activate_name = CommandName("instance.activate_job")

    provision_command = derive_ingress_command_id(typed_key, provision_name)
    provisioning_message = derive_message_id(provision_command, 0)
    open_command = derive_downstream_command_id(provisioning_message, open_name)
    opened_message = derive_message_id(open_command, 0)
    activation_command = derive_downstream_command_id(opened_message, activate_name)

    assert derive_job_id(typed_key) == derive_job_id(typed_key)
    assert provision_command == derive_ingress_command_id(typed_key, provision_name)
    assert provisioning_message == derive_message_id(provision_command, 0)
    assert open_command == derive_downstream_command_id(provisioning_message, open_name)
    assert activation_command == derive_downstream_command_id(
        opened_message,
        activate_name,
    )


@given(first=_keys, second=_keys)
def test_distinct_keys_never_share_create_identity(first: str, second: str) -> None:
    if first == second:
        return
    first_key = IdempotencyKey(first)
    second_key = IdempotencyKey(second)

    assert derive_job_id(first_key) != derive_job_id(second_key)
    assert derive_ingress_command_id(
        first_key,
        CommandName("instance.provision_job"),
    ) != derive_ingress_command_id(
        second_key,
        CommandName("instance.provision_job"),
    )
