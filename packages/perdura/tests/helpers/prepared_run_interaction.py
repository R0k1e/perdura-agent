"""Consume a native Run interaction through its prepared boundary."""

from helpers.native_run_operation_boundary import NativeProviderContext


async def prepared_run_interaction(executor, operation, arguments):
    context = NativeProviderContext(executor)
    prepared = await executor.prepare_interaction(operation, arguments, context)
    try:
        await context.require_permissions(
            prepared.requirements,
            ownership=prepared.ownership,
            refusal_aliases=prepared.refusal_aliases,
        )
        return await prepared.invoke(context)
    finally:
        prepared.close()
