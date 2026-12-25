"""Drive actual canonical communication preparation and current permission checks."""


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
