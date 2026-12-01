"""Drive actual canonical communication preparation and current permission checks."""

from perdura.abi.plugin.channel import ChannelOperation
from perdura.primitive.identities import OperationId

from helpers.native_run_operation_boundary import NativeProviderContext


async def prepared_channel(executor, operation, arguments, *, context=None):
    if context is None:
        context = NativeProviderContext(executor)
    prepared = await executor.prepare_channel(
        ChannelOperation(operation), arguments, context
    )
    try:
        await context.require_permissions(
            prepared.requirements,
            ownership=prepared.ownership,
            refusal_aliases=prepared.refusal_aliases,
        )
        return await prepared.invoke(context)
    finally:
        prepared.close()


async def prepared_native_channel(boundary, operation, arguments):
    executor = boundary.executor(
        str(operation),
        arguments,
        operation_id=OperationId(f"channel-fixture-{len(boundary.commands)}"),
    )
    return await prepared_channel(executor, operation, arguments)


async def prepared_provider_call(provider, arguments, context):
    registration = next(
        item for item in provider.ops() if item.name == str(context.request.name)
    )
    if registration.prepare is None:
        raise AssertionError("The provider call must use its preparation boundary")
    prepared = await registration.prepare(arguments, context)
    try:
        await context.require_permissions(
            prepared.requirements, ownership=prepared.ownership
        )
        return await prepared.invoke(context)
    finally:
        prepared.close()
