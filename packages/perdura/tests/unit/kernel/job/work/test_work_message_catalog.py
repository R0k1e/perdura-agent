from perdura.kernel.context.work.definitions import work_message_definitions
from perdura.kernel.context.work.messages import (
    WORK_COMPLETED,
    reduce_work_message,
)
from perdura.kernel.context.work.models import (
    WorkCompleted,
)
from perdura.primitive.identities import SchemaVersion


def test_work_completed_decodes_the_current_typed_shape_through_the_registry() -> None:
    """`work.completed` has one current payload declaration.

    The destructive pre-release reset (message-log-payload-migration-authority)
    deleted the bare-``MessageId`` and typed-Message-only legacy shapes this
    name used to carry at versions 1 and 2; the sole registered definition now
    reads the current shape directly -- ``work_item_id`` alone, since
    ``output_refs`` is deleted outright.
    """

    definitions = work_message_definitions(reduce_work_message)
    definition = next(
        definition for definition in definitions if definition.name == WORK_COMPLETED
    )

    decoded = definition.decode_payload(
        {"work_item_id": "work-current"},
        from_version=SchemaVersion(1),
    )

    assert isinstance(decoded, WorkCompleted)
    assert decoded.work_item_id == "work-current"
