"""Reviewed persisted shapes of the Context declaration partitions and Messages."""

from __future__ import annotations

from perdura.abi.notice.message_name import MessageName
from perdura.infra.persistence.structure_digests.structure import PersistedStructure
from perdura.kernel.messaging.actor_state_partitions import ActorStatePartition

STRUCTURES: dict[ActorStatePartition | MessageName, PersistedStructure] = {
    ActorStatePartition.CONTEXT_DECLARATION: PersistedStructure(
        digest="a2d6678d23a16dd69417b5ce471092d8dd7c08081c2c34c4f0e0cde8ee505b52"  # pragma: allowlist secret
    ),
    MessageName("context.workspace_granted"): PersistedStructure(
        digest="935b9c01f174ebc2c343061e489a916241a3a84f031d2b65b83f144513dfe74f"  # pragma: allowlist secret
    ),
    MessageName("context.builtin_plugins_upgraded"): PersistedStructure(
        digest="0756c7e0dccf6e069b342b329266b3e9a60cda403125b45a994d4693aa64d3b5"
    ),
    MessageName("context.permissions_changed"): PersistedStructure(
        digest="9378663b06cb60230f40adc912f71da8689e7fd0effd60e558dc29ba78042b9b"
    ),
    MessageName("context.plugin_bound"): PersistedStructure(
        digest="3a40ed6a083edb542a4a3019e5ac35062219f5ef4ba92aa8cfd88bb43919aad7"
    ),
    MessageName("context.plugin_configuration_released"): PersistedStructure(
        digest="33b0841c7679725252c88666787433cffd11e58310c9a46f578227970e862831"
    ),
    MessageName("context.plugin_configured"): PersistedStructure(
        digest="63485661942132d6dac36725787ef053084f4cc0e5239a4deca45eb3a9f745fb"
    ),
    MessageName("context.plugin_disabled"): PersistedStructure(
        digest="33b0841c7679725252c88666787433cffd11e58310c9a46f578227970e862831"
    ),
    MessageName("context.plugin_released"): PersistedStructure(
        digest="33b0841c7679725252c88666787433cffd11e58310c9a46f578227970e862831"
    ),
    MessageName("context.resource_grants_changed"): PersistedStructure(
        digest="1e7b57cdc2b494a571be71566385c1ff5ccc496bfc01b299fb7745d51e21ebd3"
    ),
    MessageName("context.secret_changed"): PersistedStructure(
        digest="003fd76c93502ec11bd56c5fae49dda239b1b1c84a1460aeaf4da80d02fb3e0e"
    ),
    MessageName("context.settings_changed"): PersistedStructure(
        digest="2b86d6b36b0d9b5e18b1e06914df9b63c134aa7181783d93991806cbc27e0050"
    ),
}
