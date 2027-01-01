"""Drive actual canonical communication preparation and current permission checks."""

from perdura.abi.plugin.channel import ChannelOperation

from helpers.code_call_operations import CodeCallProviderContext


async def prepared_channel(executor, operation, arguments, *, context=None):
    """One Channel call of `executor`, prepared, permitted and run."""

    if context is None:
        context = CodeCallProviderContext(executor)
    prepared = await executor.prepare_host_operation(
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
