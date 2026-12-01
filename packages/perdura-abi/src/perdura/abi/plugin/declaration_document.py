"""Digest-bound declaration data produced by package admission.

Factories receive a runtime context and return an object owned by that Context
or Host scope. Shared package modules never own Context or Run mutable state.
"""

from __future__ import annotations

from enum import StrEnum

from perdura.abi.json import JsonObject
from perdura.abi.notice.agent_context import (
    AgentDataPlaneSectionKindValue,
    SectionPlacement,
)
from perdura.abi.notice.json_migration import JsonMigrationChain
from perdura.abi.notice.message_declaration import (
    StoredMessageDefinition,
    StoredMessagePresentation,
)
from perdura.abi.notice.message_name import MessageName
from perdura.abi.plugin.configuration import (
    PluginConfigCredentialField,
    PluginConfigEditorKind,
    PluginConfigInheritanceUnit,
    PluginConfigOperatorOwnedField,
)
from perdura.abi.plugin.data_plane import (
    DataPlanePathsSource,
)
from perdura.abi.plugin.declarations import (
    PluginKernelRegistrarDocument as PluginKernelRegistrarDocument,
)
from perdura.abi.plugin.declarations import (
    PluginModuleDocsDeclaration,
    PluginModuleHandleFactoryDeclaration,
    PluginModuleShapeDocsDeclaration,
    PluginTopLevelShapeDocsDeclaration,
    PluginUiSurfaceDeclaration,
)
from perdura.abi.plugin.declarations import (
    PluginOperationDocument as PluginOperationDocument,
)
from perdura.abi.plugin.declarations import (
    kernel_registrar_document as kernel_registrar_document,
)
from perdura.abi.plugin.delivery import DeliveryPolicy
from perdura.abi.plugin.gateway import (
    IMCapability,
    IMDeliveryTransport,
    IMIngressMechanism,
    IMMediaKind,
    IMProviderSpec,
    IMSetupField,
    IMSetupMode,
)
from perdura.abi.plugin.hooks import HookPhase
from perdura.abi.plugin.media import ProviderMediaCapability
from perdura.abi.plugin.module_reference import PluginCallableReference
from perdura.abi.plugin.ownership import OwnerScopeKind
from perdura.abi.plugin.port import PluginPort
from perdura.abi.plugin.provider import (
    AccountUsageAccessMode,
    ProviderCredentialMode,
    WireProtocol,
)
from perdura.abi.plugin.sandbox_bindings import (
    PluginHandleClassSpec,
    ToolClassSpec,
)
from perdura.abi.plugin.surfaces import PluginSurface, PluginSurfaceSet
from perdura.abi.tool.taught_passage import SkillTaughtPassages, TaughtPassage
from perdura.primitive.identities import PluginContentDigest, SchemaVersion
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictInt,
    TypeAdapter,
    model_validator,
)

PLUGIN_DECLARATION_FORMAT_ID = "perdura.plugin-declarations"
PLUGIN_DECLARATION_FORMAT_REVISION = 1
PLUGIN_DECLARATION_MIGRATIONS = JsonMigrationChain(
    owner=PLUGIN_DECLARATION_FORMAT_ID,
    version_field="format_revision",
    baseline=SchemaVersion(1),
    current=SchemaVersion(PLUGIN_DECLARATION_FORMAT_REVISION),
)
_JSON_DOCUMENT = TypeAdapter(JsonObject)


class DeclarationData(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class PluginToolSurfaceDocument(DeclarationData):
    module: str = ""
    doc_parent_module_name: str = ""
    tools: tuple[ToolClassSpec, ...] = ()
    handles: tuple[PluginHandleClassSpec, ...] = ()
    module_docs: tuple[PluginModuleDocsDeclaration, ...] = ()
    module_shape_docs: tuple[PluginModuleShapeDocsDeclaration, ...] = ()
    top_level_shape_docs: tuple[PluginTopLevelShapeDocsDeclaration, ...] = ()
    module_handle_factories: tuple[PluginModuleHandleFactoryDeclaration, ...] = ()
    kernel_op_registrars: tuple[PluginKernelRegistrarDocument, ...] = ()
    taught_passages: tuple[TaughtPassage, ...] = ()
    skill_taught_passages: tuple[SkillTaughtPassages, ...] = ()


class PluginProviderCallback(StrEnum):
    ACCOUNT_USAGE_FETCHER = "account_usage_fetcher"
    MODEL_LISTER = "model_lister"
    AUTH_STATUS_PROVIDER = "auth_status_provider"
    AUTH_STATE_RESOLVER = "auth_state_resolver"
    SEARCH_EXECUTOR = "search_executor"
    SEARCH_ROUTE_PREPARER = "search_route_preparer"
    SEARCH_CREDENTIAL_PREPARER = "search_credential_preparer"
    MEDIA_CAPABILITY_RESOLVER = "media_capability_resolver"
    MODEL_PRICE_RESOLVER = "model_price_resolver"


class PluginProviderCapabilityMetadata(DeclarationData):
    provider_name: str
    credential_mode: ProviderCredentialMode = ProviderCredentialMode.API_KEY
    auth_label: str = ""
    auth_copy: str = ""
    requires_api_key: bool | None = None
    accepts_auth_file: bool | None = None
    account_usage_access_mode: AccountUsageAccessMode = AccountUsageAccessMode.NONE
    runtime_methods: frozenset[PluginProviderCallback] = frozenset()
    login_hint: str = ""
    quick_setup_hint: str = ""
    media_capabilities: tuple[ProviderMediaCapability, ...] = ()
    equivalent_api_provider: str = ""
    supports_prompt_cache: bool = False
    supports_custom_base_url: bool = False
    supports_non_streaming: bool = False
    wire_protocol: WireProtocol
    search_protocol: WireProtocol | None = None
    debug_default_base_url: str | None = None


class PluginProviderMetadata(DeclarationData):
    name: str
    provider_names: tuple[str, ...]
    catalog_provider_names: tuple[str, ...] = ()
    capabilities: tuple[PluginProviderCapabilityMetadata, ...] = ()
    description: str = ""
    tokenizer_label: str = ""
    sandbox_env_mutator: bool = False
    implementations: tuple[PluginCallableReference, ...] = ()


class PluginProviderSurfaceDocument(DeclarationData):
    factory: PluginCallableReference
    metadata: PluginProviderMetadata


class PluginGatewayCallback(StrEnum):
    PERMISSION_IDENTITY = "permission_identity"
    NORMALIZE_SESSION_KEY = "normalize_session_key"
    BUILD_STARTUP_ADAPTER = "build_startup_adapter"
    BUILD_RESTORED_ADAPTER = "build_restored_adapter"
    PERSIST_RUNTIME_CONFIG = "persist_runtime_config"
    NEEDS_INTERACTIVE_LOGIN = "needs_interactive_login"
    RUN_SETUP_SESSION = "run_setup_session"
    VERIFY_CONNECTIVITY = "verify_connectivity"


class PluginGatewayMetadata(DeclarationData):
    platform: str
    connect_tool_name: str
    connect_description: str
    connect_signature: str
    delivery_policy: DeliveryPolicy
    supported_owner_scopes: frozenset[OwnerScopeKind] = frozenset()
    delivery_transport: IMDeliveryTransport = IMDeliveryTransport.ADAPTER
    delivery_supports_idempotency: bool = False
    capabilities: frozenset[IMCapability] = frozenset()
    supported_media: frozenset[IMMediaKind] = frozenset()
    ingress_mechanisms: frozenset[IMIngressMechanism] = frozenset()
    setup_hint: str = ""
    setup_mode: IMSetupMode = IMSetupMode.CREDENTIAL
    required_user_inputs: tuple[str, ...] = ()
    secret_inputs: tuple[str, ...] = ()
    user_instructions: tuple[str, ...] = ()
    agent_actions: tuple[str, ...] = ()
    first_message_instruction: str = "After setup is complete, send one message to the bot so the session can be discovered."
    setup_fields: tuple[IMSetupField, ...] = ()
    known_limitations: tuple[str, ...] = ()
    post_connect_discovery: str = "Setup completes as soon as the server-side connectivity check passes. To bind a session for replies, have the user send the bot a message, then call profile.sessions() and send through the discovered handle."
    status_probe: str = ""
    runtime_methods: frozenset[PluginGatewayCallback] = frozenset()


class PluginGatewaySurfaceDocument(DeclarationData):
    factory: PluginCallableReference
    metadata: PluginGatewayMetadata


def gateway_metadata(spec: IMProviderSpec) -> PluginGatewayMetadata:
    """Capture gateway facts without retaining its configured runtime callbacks."""

    return PluginGatewayMetadata.model_validate(
        {
            **{
                field: getattr(spec, field)
                for field in PluginGatewayMetadata.model_fields
                if field != "runtime_methods"
            },
            "runtime_methods": frozenset(
                callback
                for callback in PluginGatewayCallback
                if getattr(spec, callback.value) is not None
            ),
        }
    )


class PluginMemorySurfaceDocument(DeclarationData):
    factory: PluginCallableReference
    name: str
    injection_rule: str
    available: bool = True


class PluginPortProviderDocument(DeclarationData):
    port_name: str
    factory: PluginCallableReference
    timeout_ms: int = Field(gt=0)


class PluginPortSurfaceDocument(DeclarationData):
    ports: tuple[PluginPort, ...] = ()
    providers: tuple[PluginPortProviderDocument, ...] = ()


class PluginMessageGuideDocument(DeclarationData):
    target: MessageName
    contributor_id: str
    contributor: PluginCallableReference
    injection_rule: str


class PluginMessageGuideSurfaceDocument(DeclarationData):
    contributions: tuple[PluginMessageGuideDocument, ...] = ()


class PluginHookDocument(DeclarationData):
    name: str
    phase: HookPhase
    factory: PluginCallableReference
    tool_names: frozenset[str] = frozenset()


class PluginHookSurfaceDocument(DeclarationData):
    hooks: tuple[PluginHookDocument, ...] = ()


class PluginDataPlaneSurfaceDocument(DeclarationData):
    section_kind: AgentDataPlaneSectionKindValue
    title: str
    paths: DataPlanePathsSource | None = None
    provider: PluginCallableReference | None = None
    placement: SectionPlacement = SectionPlacement.DEFINITION

    @model_validator(mode="after")
    def _one_source(self) -> PluginDataPlaneSurfaceDocument:
        if (self.paths is None) == (self.provider is None):
            raise ValueError("A data-plane declaration requires exactly one source")
        return self


class PluginConfigProviderDocument(DeclarationData):
    factory: PluginCallableReference
    plugin_name: str | None = None
    editor_kind: PluginConfigEditorKind = PluginConfigEditorKind.GENERIC
    inheritance_units: tuple[PluginConfigInheritanceUnit, ...] = ()
    operator_owned_fields: tuple[PluginConfigOperatorOwnedField, ...] = ()
    credential_fields: tuple[PluginConfigCredentialField, ...] = ()
    gateway_credential_field: str | None = None


class PluginConfigSurfaceDocument(DeclarationData):
    config_providers: tuple[PluginConfigProviderDocument, ...] = ()


class PluginRuntimeConfigSurfaceDocument(DeclarationData):
    im_config_provider: PluginConfigProviderDocument | None = None
    browser_runtime_config_reader: PluginCallableReference | None = None
    mcp_effective_servers_reader: PluginCallableReference | None = None


class PluginDeclarationDocument(DeclarationData):
    format_revision: StrictInt = PLUGIN_DECLARATION_FORMAT_REVISION
    content_digest: PluginContentDigest
    tools: tuple[PluginToolSurfaceDocument, ...] = ()
    gateways: tuple[PluginGatewaySurfaceDocument, ...] = ()
    providers: tuple[PluginProviderSurfaceDocument, ...] = ()
    memory: tuple[PluginMemorySurfaceDocument, ...] = ()
    ports: tuple[PluginPortSurfaceDocument, ...] = ()
    ui: tuple[PluginUiSurfaceDeclaration, ...] = ()
    message_guides: tuple[PluginMessageGuideSurfaceDocument, ...] = ()
    hooks: tuple[PluginHookSurfaceDocument, ...] = ()
    data_plane: tuple[PluginDataPlaneSurfaceDocument, ...] = ()
    config: tuple[PluginConfigSurfaceDocument, ...] = ()
    runtime_config: tuple[PluginRuntimeConfigSurfaceDocument, ...] = ()
    message_definitions: tuple[StoredMessageDefinition, ...] = ()
    message_presentations: tuple[StoredMessagePresentation, ...] = ()

    @model_validator(mode="after")
    def _current_revision(self) -> PluginDeclarationDocument:
        if self.format_revision != PLUGIN_DECLARATION_FORMAT_REVISION:
            raise ValueError("Unsupported plugin declaration document revision")
        for surface in self.tools:
            bindings = (
                *(tool.package for tool in surface.tools),
                *(
                    tool.check_failed.package
                    for tool in surface.tools
                    if tool.check_failed is not None
                ),
                *(handle.binding.package for handle in surface.handles),
                *(
                    factory.factory.package
                    for factory in surface.module_handle_factories
                ),
            )
            if any(binding is not None for binding in bindings):
                raise ValueError("Stored declarations carry no runtime package roots")
            if any(tool.contract.bounds for tool in surface.tools) or any(
                entry.docs.bounds for entry in surface.module_docs
            ):
                raise ValueError(
                    "Stored declaration text requires admission-filled bounds"
                )
        if any(contribution.plugin_root is not None for contribution in self.ui):
            raise ValueError("Stored UI declarations carry no runtime package roots")
        return self

    def provided_surfaces(self) -> PluginSurfaceSet:
        """Surface inventory shared by admission and Host projections."""

        return frozenset(
            surface
            for surface, declarations in (
                (PluginSurface.TOOL, self.tools),
                (PluginSurface.IM, self.gateways),
                (PluginSurface.PROVIDER, self.providers),
                (PluginSurface.MEMORY, self.memory),
                (PluginSurface.PORT, self.ports),
                (PluginSurface.UI, self.ui),
                (PluginSurface.MESSAGE_GUIDE, self.message_guides),
                (PluginSurface.HOOK, self.hooks),
                (PluginSurface.DATA_PLANE, self.data_plane),
                (PluginSurface.CONFIG, self.config),
            )
            if declarations
        )


def decode_plugin_declaration_document(source: bytes) -> PluginDeclarationDocument:
    """Read a supported declaration revision through the shared JSON upgrader."""

    payload = _JSON_DOCUMENT.validate_json(source)
    upgraded = PLUGIN_DECLARATION_MIGRATIONS.migrate(payload)
    return PluginDeclarationDocument.model_validate(upgraded)
