"""Inferences share the configuration, and the parts of one, they have in common."""

from itertools import pairwise
from pathlib import Path

import pytest
from helpers.context_store import CONTEXT, ContextStore, open_context_store
from perdura.abi.tool.availability import AgentRole
from perdura.kernel.context.configuration_rows import (
    keep_configuration,
    kept_configuration,
)
from perdura.kernel.context.models import (
    ContextDeclarations,
    ContextPluginConfiguration,
    ContextRecord,
)
from perdura.kernel.context.resolution import (
    ContextLineage,
    ResolvedContext,
    resolve_context,
)
from perdura.kernel.context.rows import CONFIGURATION, CONFIGURATION_PART
from perdura.kernel.plugin_configuration import ValidatedPluginConfig
from perdura.primitive.identities import MessageId, PluginContentDigest, PluginName


def _configuration(revision: int) -> ResolvedContext:
    """What one more title change resolves to; the long Plugin values stay."""

    configured = ContextPluginConfiguration(
        name=PluginName("ledger"),
        config=ValidatedPluginConfig(
            content_digest=PluginContentDigest("a" * 64),
            values={f"account-{item}": "settled every month" for item in range(60)},
        ),
        configuration_message_id=MessageId("configured"),
    )
    record = ContextRecord(
        context_id=CONTEXT,
        parent_context_id=None,
        layer=AgentRole.PERSONAL,
        title=f"Title {revision}",
        instructions="",
        revision=revision,
        declarations=ContextDeclarations(plugin_configurations=(configured,)),
    )
    return resolve_context(ContextLineage(nodes=(record,)))


async def _kept_bytes(store: ContextStore) -> int:
    rows = await store.read(
        lambda rows: (*rows.all(CONFIGURATION), *rows.all(CONFIGURATION_PART))
    )
    return sum(len(row.model_dump_json().encode()) for row in rows)


@pytest.mark.anyio
async def test_one_configuration_is_kept_once_however_many_name_it(tmp_path: Path):
    store = await open_context_store(tmp_path / "domain.db")
    for _ in range(3):
        await store.step(lambda tx: keep_configuration(tx, _configuration(0)))
    assert len(await store.read(lambda rows: rows.all(CONFIGURATION))) == 1
    await store.log.close()


@pytest.mark.anyio
@pytest.mark.parametrize("first_is_whole", (False, True), ids=("new", "released"))
async def test_a_settings_change_stores_only_what_changed(
    tmp_path: Path, first_is_whole: bool
):
    store = await open_context_store(tmp_path / "domain.db")
    configurations = [_configuration(revision) for revision in range(6)]
    references, kept = [], []
    if first_is_whole:
        # A released build wrote each configuration as one body.
        await store.step(lambda tx: tx.put(configurations[0]))
    for configuration in configurations:

        def keeps(tx, configuration=configuration) -> None:
            references.append(keep_configuration(tx, configuration))

        await store.step(keeps)
        kept.append(await _kept_bytes(store))
    whole = len(configurations[0].model_dump_json().encode())
    # The first divided configuration brings the shared parts with it.
    for before, after in pairwise(kept[int(first_is_whole) :]):
        assert after - before < whole / 3
    assert [
        await store.read(lambda rows, item=item: kept_configuration(rows, item))
        for item in references
    ] == configurations
    await store.log.close()
