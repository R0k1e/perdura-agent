from __future__ import annotations

from collections.abc import Mapping

from perdura.abi.plugin.config_provider import PluginConfigProvider
from perdura.abi.plugin.configuration import (
    PluginConfigCredentialField,
    PluginConfigEditorKind,
    PluginConfigInheritanceUnit,
    PluginConfigNormalization,
    PluginConfigOperatorOwnedField,
)
from perdura.abi.plugin.configuration_port import PluginConfigService
from perdura.abi.plugin.manifest import PluginManifest
from perdura.abi.plugin.runtime_settings import (
    MCPSettingsPatch,
    MCPSettingsView,
)

MCP_CONFIG_INHERITANCE_UNITS = (
    PluginConfigInheritanceUnit(field_name="servers", identity_key="name"),
    PluginConfigInheritanceUnit(field_name="credentials", identity_key="connect_id"),
)
MCP_CONFIG_OPERATOR_OWNED_FIELDS = tuple(
    PluginConfigOperatorOwnedField(field_name="servers", entry_field=member)
    for member in ("command", "args", "env", "cwd", "url", "transport")
)
# URI credentials are typed references and are withheld recursively by the
# shared configuration projection. Public userinfo text and an explicit empty
# query-credential map remain public; neither whole member is a secret value.
MCP_CONFIG_CREDENTIAL_FIELDS = (
    *(
        PluginConfigCredentialField(field_name="servers", member=member)
        for member in ("command", "args", "env", "headers")
    ),
    *(
        PluginConfigCredentialField(field_name="credentials", member=member)
        for member in ("env", "headers")
    ),
)


class McpPluginConfigProvider(PluginConfigProvider):
    @property
    def editor_kind(self) -> PluginConfigEditorKind:
        return PluginConfigEditorKind.MCP

    def inheritance_units(self) -> tuple[PluginConfigInheritanceUnit, ...]:
        """Servers and package credentials are separate owner units.

        A Job or Task naming one server replaces the parent's server of that
        name and leaves every other server an operator configured reachable.
        A credential binding is addressed by the package-qualified connect id;
        it never merges into a package launch declaration.
        """

        return MCP_CONFIG_INHERITANCE_UNITS

    def operator_owned_fields(self) -> tuple[PluginConfigOperatorOwnedField, ...]:
        """What an ownerless server entry launches is the operator's to say.

        Launch fields remain structural operator configuration. Connections
        authorize the prepared declaring owner, server name and endpoint or
        launch descriptor, so changing a target cannot reuse an unrelated
        server grant. Package credential bindings remain independently writable
        and never replace the package's launch declaration.
        """

        return MCP_CONFIG_OPERATOR_OWNED_FIELDS

    def credential_fields(self) -> tuple[PluginConfigCredentialField, ...]:
        """What a server is launched with, and what it is given, is not read back.

        The same members `mcp.list()` withholds: an entry's launch command and
        its arguments, and the environment and headers a credential travels in.
        Its name, transport, safe public address and description are read.
        Query and userinfo secret references use the shared recursive withholding
        rule; explicitly typed public userinfo is not a credential value.
        """

        return MCP_CONFIG_CREDENTIAL_FIELDS

    def read_values(
        self,
        *,
        manifest: PluginManifest,
        stored_values: Mapping[str, object],
        service: PluginConfigService,
    ) -> dict[str, object]:
        del manifest, service
        return MCPSettingsView.model_validate(dict(stored_values)).model_dump(
            mode="json"
        )

    def normalize(
        self,
        *,
        manifest: PluginManifest,
        values: Mapping[str, object],
    ) -> PluginConfigNormalization:
        patch = MCPSettingsPatch.model_validate(dict(values))
        del manifest
        return PluginConfigNormalization(
            payload={
                "servers": [server.model_dump(mode="json") for server in patch.servers],
                "credentials": [
                    credential.model_dump(mode="json")
                    for credential in patch.credentials
                ],
                "mcp_eager_activation": patch.mcp_eager_activation,
            },
        )
