from __future__ import annotations

from perdura.kernel.context.code_run_state import code_run_id_of
from perdura.kernel.messaging.idempotency import (
    derive_message_id,
    derive_resource_id,
    derive_work_item_id,
)
from perdura.primitive.hash import sha256_hex
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import CommandId
from perdura.primitive.object_identity import ObjectKind, is_short_object_id
from perdura.primitive.operation_identity import derive_operation_id


def test_derived_objects_take_the_short_form_and_a_retry_derives_the_same_one() -> None:
    command_id = CommandId(sha256_hex("a command"))

    message = derive_message_id(command_id, 0)
    work_item = derive_work_item_id("o_3k9xqa7m2pdt")
    resource = derive_resource_id(IdempotencyKey("a key"))
    operation = derive_operation_id(step_id="step", operation_ordinal=2)

    assert is_short_object_id(message, ObjectKind.MESSAGE)
    assert is_short_object_id(work_item, ObjectKind.WORK_ITEM)
    assert is_short_object_id(resource, ObjectKind.FILE)
    assert is_short_object_id(operation, ObjectKind.OPERATION)
    assert is_short_object_id(code_run_id_of(command_id), ObjectKind.CODE_RUN)
    assert message == derive_message_id(command_id, 0)
    assert message != derive_message_id(command_id, 1)
    assert work_item == derive_work_item_id("o_3k9xqa7m2pdt")
