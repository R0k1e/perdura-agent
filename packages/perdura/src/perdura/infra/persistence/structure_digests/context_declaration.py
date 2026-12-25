"""Reviewed persisted shapes of the Context declaration rows and Messages."""

from __future__ import annotations

from perdura.abi.notice.message_name import MessageName
from perdura.infra.persistence.structure_digests.structure import PersistedStructure

ROWS: dict[str, PersistedStructure] = {
    "settings": PersistedStructure(
        digest="98f84567960e6ad4b5154633d70d73be99748df3a48d18b4e3d94671e7bcec42"  # pragma: allowlist secret
    ),
    "plugin_binding": PersistedStructure(
        digest="29e10ef37f96b3042df3172eb91f46312ea4c93185601cbfd1ba5417315b325e"  # pragma: allowlist secret
    ),
    "plugin_configuration": PersistedStructure(
        digest="ede65d55dbe5e7ce20f0d3eb1e547134f4ee28faaae18b7c78cc14dc64b32a23"  # pragma: allowlist secret
    ),
    "plugin_disablement": PersistedStructure(
        digest="07b91c182c1eb8a91c5c96c997caa4aa9d31318532e4f51b7217c30b802f94bb"  # pragma: allowlist secret
    ),
    "secret_binding": PersistedStructure(
        digest="1adc0b53545b3b4c6b6d73f8d25796291c07977e28c3bb1b45a265f64d6216a7"  # pragma: allowlist secret
    ),
    "secret_disablement": PersistedStructure(
        digest="edd9581cb05e7fa4e3fea3231f17901c1094f1997c359e35baaf5eaf8a138449"  # pragma: allowlist secret
    ),
    "permission_rule": PersistedStructure(
        digest="58bbe8c40a107903634af22391197d03bf50acbb68bd7ae54c64ac86b42035ba"  # pragma: allowlist secret
    ),
    "resource_grant": PersistedStructure(
        digest="cfdb6316d24590c080ec5a86ce562a7b49cf7854da38b850d356f656259b19c1"  # pragma: allowlist secret
    ),
    "workspace_grants": PersistedStructure(
        digest="01efb0e1acc60a5fd3f8062abb058e3544f1fef6c175efdbcbf645e2c0e92779"  # pragma: allowlist secret
    ),
}

STRUCTURES: dict[MessageName, PersistedStructure] = {
    MessageName("context.workspace_granted"): PersistedStructure(
        digest="935b9c01f174ebc2c343061e489a916241a3a84f031d2b65b83f144513dfe74f"  # pragma: allowlist secret
    ),
    MessageName("context.workspace_grant_revoked"): PersistedStructure(
        digest="95e0d96bd943f7255e220e1da042697fe0714648718e3ecf5ebb994f851b70d6"  # pragma: allowlist secret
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
