"""Dashboard Plugin contracts."""

from __future__ import annotations

from enum import StrEnum
from typing import Annotated, Literal

from perdura.abi.json import JsonObject
from perdura.abi.notice.message_definition_schema import MessageDefinitionSchema
from perdura.abi.notice.message_name import MessageName
from perdura.abi.plugin.browser import BrowserBackend
from perdura.abi.plugin.catalog import (
    PluginAdmissionStatus,
    PluginArtifactLocation,
    PluginBindingLoadState,
    PluginBindingsView,
    PluginBindingView,
    PluginCatalogFamilyView,
    PluginCatalogVersionView,
    PluginCatalogView,
    PluginComponent,
    PluginMutationState,
    PluginOwnerReference,
)
from perdura.abi.plugin.configuration import (
    PluginConfigEditorKind,
    PluginConfigEntryRemoval,
    PluginConfigInheritanceUnit,
    PluginConfigState,
    PluginConfigValueSource,
)
from perdura.abi.plugin.external import (
    PluginExternalCandidateId,
    PluginExternalCandidateKind,
    PluginExternalCandidateReason,
    PluginExternalCandidateStatus,
    PluginExternalCandidatesView,
    PluginExternalCandidateView,
    PluginExternalComponentKind,
    PluginExternalContentsView,
    PluginExternalDroppedComponent,
    PluginExternalDroppedKind,
    PluginExternalKeptComponent,
    PluginExternalSource,
    PluginExternalSourceStatusView,
)
from perdura.abi.plugin.filesystem import PluginFilesystemPlaneSpec
from perdura.abi.plugin.gateway import (
    GatewayProfileId,
    GatewaySessionId,
    IMAccountPermissionIdentity,
    IMIngressMechanism,
    IMProfileStatus,
    IMSetupContract,
    IMSetupField,
    IMSetupMode,
    IMSetupSessionState,
    IMSetupSessionStatus,
    IMSetupStep,
)
from perdura.abi.plugin.hooks import HookPhase
from perdura.abi.plugin.im_presence import IMBotIdentity, IMConnectionPresence
from perdura.abi.plugin.localized_text import LocalizedText
from perdura.abi.plugin.manifest import (
    PluginDependency,
    PluginPythonDependency,
)
from perdura.abi.plugin.media import ProviderMediaCapability
from perdura.abi.plugin.ownership import OwnerScopeKind
from perdura.abi.plugin.port import (
    PluginPortActivationPolicy,
    PluginPortAuth,
    PluginPortScope,
)
from perdura.abi.plugin.provider import AccountUsageAccessMode, ProviderCredentialMode
from perdura.abi.plugin.provider_search import WebSearchProvider
from perdura.abi.plugin.runtime_settings import (
    McpCredentialBinding,
    MCPServerConfig,
    McpTransport,
)
from perdura.abi.plugin.skill_declaration import PluginSkillDeclaration
from perdura.abi.plugin.ui import UiView
from perdura.abi.tool.directory import ToolDirectoryNode
from perdura.abi.tool.specification import HandleSpec, ToolSpec
from perdura.primitive.identities import (
    ContextId,
    InferenceAddress,
    MessageId,
    PluginContentDigest,
    PluginName,
    PluginVersion,
)
from pydantic import BaseModel, ConfigDict, Field, JsonValue, RootModel

# These names are the Plugin catalog vocabulary, defined once in the ABI package
# and re-exported here. They were previously declared a second time in this
# module with identical fields, which pydantic treats as unrelated types: the
# application built ABI instances, this module's response models demanded the
# local copies, and every catalog read failed validation with "Input should be
# a valid dictionary or instance of PluginBindingView" against a value whose
# type was exactly PluginBindingView.


class PluginActivatedView(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    name: PluginName
    version: PluginVersion
    scope: OwnerScopeKind
    status: PluginMutationState
    activation_message_id: MessageId


class PluginDeactivatedView(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    name: PluginName
    scope: OwnerScopeKind
    status: PluginMutationState


class PluginRemovalRefusalKind(StrEnum):
    ABSENT = "absent"
    BUILTIN = "builtin"
    BOUND = "bound"
    SKILL_PINNED = "skill_pinned"
    DEPENDENCY = "dependency"


class PluginSkillReference(BaseModel):
    """One ACTIVE discovered Task Skill that pins an exact package."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    owner: PluginOwnerReference
    skill_name: str


class PluginPackageReference(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    name: PluginName
    version: PluginVersion


class PluginExternalImportRequest(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    candidate_ids: tuple[PluginExternalCandidateId, ...] = Field(
        min_length=1,
        max_length=64,
    )


class PluginRemovalAbsentRefusal(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal[PluginRemovalRefusalKind.ABSENT] = PluginRemovalRefusalKind.ABSENT


class PluginRemovalBuiltinRefusal(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal[PluginRemovalRefusalKind.BUILTIN] = PluginRemovalRefusalKind.BUILTIN


class PluginInferenceReference(BaseModel):
    """One nonterminal Inference whose frozen configuration uses the package."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    context_id: ContextId
    inference_id: InferenceAddress


class PluginRemovalBoundRefusal(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal[PluginRemovalRefusalKind.BOUND] = PluginRemovalRefusalKind.BOUND
    references: tuple[PluginOwnerReference, ...]
    # Production constructors pass the scanned tuple, including when it is empty.
    # Omitting the JSON Schema default keeps generated UI output types optional.
    inferences: tuple[PluginInferenceReference, ...] = Field(
        default_factory=tuple,
        json_schema_extra=lambda schema: schema.pop("default", None),
    )


class PluginRemovalSkillPinnedRefusal(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal[PluginRemovalRefusalKind.SKILL_PINNED] = (
        PluginRemovalRefusalKind.SKILL_PINNED
    )
    references: tuple[PluginSkillReference, ...]


class PluginRemovalDependencyRefusal(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal[PluginRemovalRefusalKind.DEPENDENCY] = (
        PluginRemovalRefusalKind.DEPENDENCY
    )
    dependents: tuple[PluginPackageReference, ...]


PluginRemovalRefusal = Annotated[
    PluginRemovalAbsentRefusal
    | PluginRemovalBuiltinRefusal
    | PluginRemovalBoundRefusal
    | PluginRemovalSkillPinnedRefusal
    | PluginRemovalDependencyRefusal,
    Field(discriminator="kind"),
]


class PluginRemovalResultView(BaseModel):
    """The outcome of one removal attempt.

    Refusal is a domain answer, not a transport failure: the caller learns why the
    package stayed installed from `refusal`, which is null exactly when the package
    was removed.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: PluginName
    version: PluginVersion
    refusal: PluginRemovalRefusal | None


class PluginFamilyRemovalRefusalKind(StrEnum):
    ABSENT = "absent"
    BLOCKED = "blocked"


class PluginFamilyRemovalAbsentRefusal(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal[PluginFamilyRemovalRefusalKind.ABSENT] = (
        PluginFamilyRemovalRefusalKind.ABSENT
    )


class PluginFamilyRemovalBlockedVersion(BaseModel):
    """One version that blocked a whole-package delete, with its per-version reason."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    version: PluginVersion
    refusal: PluginRemovalRefusal


class PluginFamilyRemovalBlockedRefusal(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal[PluginFamilyRemovalRefusalKind.BLOCKED] = (
        PluginFamilyRemovalRefusalKind.BLOCKED
    )
    blocked: tuple[PluginFamilyRemovalBlockedVersion, ...]


PluginFamilyRemovalRefusal = Annotated[
    PluginFamilyRemovalAbsentRefusal | PluginFamilyRemovalBlockedRefusal,
    Field(discriminator="kind"),
]


class PluginFamilyRemovalResultView(BaseModel):
    """The outcome of one whole-package delete attempt.

    Whole-package delete is atomic: `refusal` is null exactly when every installed
    version of the family was removed. A blocked refusal enumerates every version
    that could not be removed, each carrying the same per-version reason the
    single-version removal would report; no version is removed under a blocked
    refusal.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: PluginName
    refusal: PluginFamilyRemovalRefusal | None


class DashboardPluginOptionsCatalogView(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    web_search_providers: tuple[str, ...]
    browser_backends: tuple[str, ...]


class DashboardPluginCatalogVersionView(PluginCatalogVersionView):
    """One Catalog version with the description the Dashboard shows.

    Agents read the portable `description`; `display_description` is the
    manifest's per-language text (PLUGIN-DISPLAY-TEXT-001).
    """

    display_description: LocalizedText


class DashboardPluginCatalogFamilyView(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    name: PluginName
    latest_version: PluginVersion
    versions: tuple[DashboardPluginCatalogVersionView, ...]


class DashboardPluginCatalogView(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    packages: tuple[DashboardPluginCatalogFamilyView, ...]
    bindings: PluginBindingsView


class DashboardPluginConfigFieldView(BaseModel):
    """One field the package declares, as the package declares it.

    A declared field name does not index the persisted payload: a bespoke
    editor declares the fields of one entry while persisting a list of them.
    Values and their origin are therefore carried by the view, never here.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str
    label: LocalizedText
    description: LocalizedText
    format: str
    default: str
    examples: tuple[str, ...]
    url: str
    configured: bool


class DashboardRefusedPluginConfigView(BaseModel):
    """The configuration a person saved and the shipped Plugin does not accept.

    Its values are in effect nowhere. They stay readable, with the reason, until
    the Plugin is configured again or a later version accepts them.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    refusal: str
    values: JsonObject


class DashboardPluginConfigViewBase(BaseModel):
    """One owner's configuration, in the one shape every scope answers with.

    `local_values` is what this owner set itself, in the shape the write
    accepts, so a surface changing one entry resends the rest rather than
    reconstructing them from `values`, which is what applies after the whole
    chain resolves. `inherited_sources` covers exactly what this owner did not
    set, addressing an entry when its field is a declared inheritance unit and
    the whole field otherwise; every rendered value is therefore either in
    `local_values` or has one source. `inheritance_units` are the fields whose
    value is a list of addressable entries, each naming the key that identifies
    one. `removals` are the entries this owner stated do not apply to it, which
    is what keeps "removed here" distinguishable from "never inherited", since
    an absent value means inherited.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str
    version: PluginVersion
    owner_kind: OwnerScopeKind
    owner_id: str
    read_only: bool
    config_state: PluginConfigState
    required: tuple[DashboardPluginConfigFieldView, ...] = ()
    optional: tuple[DashboardPluginConfigFieldView, ...] = ()
    local_values: JsonObject = Field(default_factory=dict)
    inherited_sources: tuple[PluginConfigValueSource, ...] = ()
    inheritance_units: tuple[PluginConfigInheritanceUnit, ...] = ()
    removals: tuple[PluginConfigEntryRemoval, ...] = ()
    refused_configuration: DashboardRefusedPluginConfigView | None = None


class DashboardBrowserConfigValuesView(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    backend: BrowserBackend
    has_touch: bool
    headless: bool


class DashboardIMProfileConfigView(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    enabled: bool
    name: str
    fields: dict[str, str] = Field(default_factory=dict)
    secret_refs: dict[str, str] = Field(default_factory=dict)
    account_identity: IMAccountPermissionIdentity | None = None


class DashboardIMConfigValuesView(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    profiles: tuple[DashboardIMProfileConfigView, ...] = ()


class DashboardIMRuntimeProfileView(DashboardIMProfileConfigView):
    connection_status: IMProfileStatus
    connection_guide: str
    ingress_mechanisms: tuple[IMIngressMechanism, ...] = ()
    inbound_supported: bool
    outbound_supported: bool
    attachment_supported: bool
    reply_addressable: bool
    connection_failure_stage: str
    connection_failure_type: str
    connection_failure_message: str


class DashboardIMRuntimeView(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    profiles: tuple[DashboardIMRuntimeProfileView, ...] = ()


class DashboardMcpConfigValuesView(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    servers: tuple[MCPServerConfig, ...] = ()
    credentials: tuple[McpCredentialBinding, ...] = ()
    # Mirrors MCPSettingsView.mcp_eager_activation (perdura.abi.plugin
    # .runtime_settings) -- this is the Dashboard read projection of the same
    # stored "tool-mcp" plugin config payload, validated generically through
    # DashboardPluginConfigView's discriminated union, so it must declare
    # every field that payload can carry or a run with the flag set fails
    # config-values validation before ever reaching RunApplicationService.
    mcp_eager_activation: bool = False


class DashboardWebSearchConfigValuesView(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    providers: tuple[WebSearchProvider, ...]
    configured_keys: tuple[str, ...] = ()
    ready_providers: tuple[WebSearchProvider, ...] = ()


class DashboardGenericPluginConfigView(DashboardPluginConfigViewBase):
    editor_kind: Literal[PluginConfigEditorKind.GENERIC] = (
        PluginConfigEditorKind.GENERIC
    )
    values: dict[str, JsonValue] = Field(default_factory=dict)
    runtime_view: None = None


class DashboardBrowserPluginConfigView(DashboardPluginConfigViewBase):
    editor_kind: Literal[PluginConfigEditorKind.BROWSER] = (
        PluginConfigEditorKind.BROWSER
    )
    values: DashboardBrowserConfigValuesView
    runtime_view: None = None


class DashboardIMPluginConfigView(DashboardPluginConfigViewBase):
    editor_kind: Literal[PluginConfigEditorKind.IM] = PluginConfigEditorKind.IM
    values: DashboardIMConfigValuesView
    runtime_view: DashboardIMRuntimeView


class DashboardMcpPluginConfigView(DashboardPluginConfigViewBase):
    editor_kind: Literal[PluginConfigEditorKind.MCP] = PluginConfigEditorKind.MCP
    values: DashboardMcpConfigValuesView
    runtime_view: None = None


class DashboardWebSearchPluginConfigView(DashboardPluginConfigViewBase):
    editor_kind: Literal[PluginConfigEditorKind.WEB_SEARCH] = (
        PluginConfigEditorKind.WEB_SEARCH
    )
    values: DashboardWebSearchConfigValuesView
    runtime_view: None = None


DashboardPluginConfigView = Annotated[
    DashboardGenericPluginConfigView
    | DashboardBrowserPluginConfigView
    | DashboardIMPluginConfigView
    | DashboardMcpPluginConfigView
    | DashboardWebSearchPluginConfigView,
    Field(discriminator="editor_kind"),
]


class DashboardPluginPortView(BaseModel):
    """One declared backend port.

    `input_schema_ref`/`output_schema_ref` are author-declared free-text labels.
    No registry resolves them, so a consumer presents them as declared names and
    never implies a schema it cannot show.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str
    input_schema_ref: str
    output_schema_ref: str
    auth_mode: PluginPortAuth
    scope: PluginPortScope
    activation_policy: PluginPortActivationPolicy
    description: str = ""
    im_ingress_mechanisms: tuple[IMIngressMechanism, ...] = ()
    im_inbound_supported: bool = False
    im_outbound_supported: bool = False
    im_attachment_supported: bool = False
    im_reply_addressable: bool = False


class DashboardPluginPortListView(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    plugin_name: PluginName
    ports: tuple[DashboardPluginPortView, ...] = ()


class DashboardPluginFileEntryView(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    path: str
    size: int


class DashboardPluginFilesystemPlaneDetailView(BaseModel):
    """One declared filesystem plane and the exact package files it copies.

    `files` is the package's own membership restricted to the plane's
    `package_relative_source`; it is never a second traversal of the source
    tree, which would admit build products the exported package never contained.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    declaration: PluginFilesystemPlaneSpec
    files: tuple[DashboardPluginFileEntryView, ...] = ()


class DashboardPluginSkillDetailView(BaseModel):
    """One discovered Skill, with the full file listing of its own directory.

    `declaration` is the SKILL.md-declared shape (name/description/entrypoint/
    when_to_use); `files` is the Skill's own directory tree, not just its
    entrypoint — "the whole folder", per the Dashboard Plugin detail page's
    scope, distinct from a Skill's single `SKILL.md`.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    declaration: PluginSkillDeclaration
    files: tuple[DashboardPluginFileEntryView, ...] = ()


class DashboardPluginHookView(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    phase: HookPhase
    hook_name: str
    tool_names: tuple[str, ...] = ()


class DashboardPluginMessageGuideView(BaseModel):
    """One guide contribution, stated as a rule rather than as an identifier.

    The prose a guide produces is computed per Message against live state and is
    execution data; it is never projected here. `injection_rule` is the
    author's static statement of the trigger and of what the guide adds.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    target: MessageName
    contributor_id: str
    injection_rule: str


class DashboardPluginProviderCapabilityView(BaseModel):
    """`ProviderCapability`'s serializable fields, projected: the type itself
    carries five optional callables (account usage/model listing/auth
    status/auth state/search) plus `arbitrary_types_allowed=True`, none of which
    cross the Dashboard contract boundary.

    A callable that decides a user-visible capability is projected as the bit it
    decides, never as the callable and never inferred from a provider name.
    `account_usage_fetcher`/`account_usage_access_mode` is the same pairing.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    provider_name: str
    credential_mode: ProviderCredentialMode
    auth_label: str = ""
    auth_copy: str = ""
    requires_api_key: bool | None = None
    accepts_auth_file: bool | None = None
    account_usage_access_mode: AccountUsageAccessMode
    login_hint: str = ""
    quick_setup_hint: str = ""
    media_capabilities: tuple[ProviderMediaCapability, ...] = ()
    supports_prompt_cache: bool = False
    debug_request_path: str = "chat/completions"
    debug_default_base_url: str | None = None
    supports_server_side_search: bool = False
    provides_model_listing: bool = False
    provides_auth_status: bool = False


class DashboardPluginProviderView(BaseModel):
    """`ProviderSpec`'s serializable fields, projected: the type itself carries a
    required `factory` callable (plus two optional callables) that cannot cross
    the Dashboard contract boundary.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str
    provider_names: tuple[str, ...] = ()
    catalog_provider_names: tuple[str, ...] = ()
    capabilities: tuple[DashboardPluginProviderCapabilityView, ...] = ()
    description: str = ""
    tokenizer_label: str = ""


class DashboardPluginDataPlanePathView(BaseModel):
    """One declared location a data-plane contribution reads from."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    root: str
    relative_path: str


class DashboardPluginDataPlaneContributionView(BaseModel):
    """One declared contribution of resident content to the Agent Data Plane.

    `section_kind` and `source_kind` are plain strings on the wire because the
    kind vocabulary is open — a contribution may name a section kind the
    runtime does not own — and this projection only displays what was
    declared. `paths` is empty for a provider source, whose content exists
    only once the host invokes it for an Inference.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    section_kind: str
    title: str
    source_kind: str
    paths: tuple[DashboardPluginDataPlanePathView, ...] = ()


class DashboardPluginDataPlaneView(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    contributions: tuple[DashboardPluginDataPlaneContributionView, ...] = ()


class DashboardPluginMemoryView(BaseModel):
    """One memory runtime, stated as a rule rather than as a provider name.

    Recalled text belongs to the Inference that recalled it and is never projected
    here. `injection_rule` is the author's static statement of where the
    contribution reaches the Agent and when it is computed.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    provider_name: str
    injection_rule: str


class DashboardPluginMcpServerView(BaseModel):
    """One package-declared MCP server projected for generic operator setup."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    connect_id: str
    key: str
    transport: McpTransport
    url: str | None = None
    description: str = ""


class PluginDependencyState(StrEnum):
    """Whether the running Host can use a Plugin's Python dependencies."""

    READY = "ready"
    MISSING = "missing"
    INSTALLING = "installing"
    RESTARTING = "restarting"
    FAILED = "failed"


class PluginDependencyInstallStage(StrEnum):
    """What a running installation is doing."""

    PACKAGES = "packages"
    PROVISIONING = "provisioning"


class DashboardPluginDependencyView(BaseModel):
    """One Plugin's declared Python dependencies and their installation."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    state: PluginDependencyState
    requirements: tuple[str, ...] = ()
    stage: PluginDependencyInstallStage | None = None
    failure: str | None = None


class DashboardPluginDetailView(BaseModel):
    """Every Plugin surface category in one response, for the Dashboard detail page.

    Static categories (filesystem/*_dependencies/ui/skills) are read straight from
    the package's own manifest and are always populated for any package this view
    can be built for at all. `message_definitions` is package content too, but a
    manifest only names each Message; the payload shape is extracted from the
    package's own definition entrypoint once, when the package is recorded.
    Runtime categories (hooks/tools/handles/message_guides/providers/data_plane/
    memory) reflect what the plugin's own `register(ctx)` call declared into the
    live Plugin Registry when the package was loaded — a fact independent of
    whether any job/task/instance scope currently holds a binding for it.

    Ports are carried by `GET /{name}/ports`, which is keyed by plugin name
    rather than by exact version and therefore stays its own endpoint.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: PluginName
    version: PluginVersion
    components: tuple[PluginComponent, ...] = ()
    filesystem: tuple[DashboardPluginFilesystemPlaneDetailView, ...] = ()
    message_definitions: tuple[MessageDefinitionSchema, ...] = ()
    python_dependencies: tuple[PluginPythonDependency, ...] = ()
    plugin_dependencies: tuple[PluginDependency, ...] = ()
    ui: UiView | None = None
    skills: tuple[DashboardPluginSkillDetailView, ...] = ()
    hooks: tuple[DashboardPluginHookView, ...] = ()
    tools: tuple[ToolSpec, ...] = ()
    handles: tuple[HandleSpec, ...] = ()
    message_guides: tuple[DashboardPluginMessageGuideView, ...] = ()
    providers: tuple[DashboardPluginProviderView, ...] = ()
    data_plane: DashboardPluginDataPlaneView
    memory: DashboardPluginMemoryView | None = None
    mcp_servers: tuple[DashboardPluginMcpServerView, ...] = ()


class DashboardIMConnectionView(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    connection_id: GatewayProfileId
    platform: str
    name: str
    enabled: bool
    source: str
    status: IMProfileStatus
    generation_id: str
    failure_stage: str
    last_error_type: str
    last_error: str
    guide: str
    expires_at: str


class DashboardIMPresenceView(BaseModel):
    """One live IM connection: the bot a person writes to, and what it heard."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    platform: str
    name: str
    owner_scope: OwnerScopeKind
    owner_id: str
    bot_name: str
    bot_avatar_url: str
    app_id: str
    open_url: str
    awaiting_first_message: bool
    last_received_at: float | None
    last_drop_reason: str
    last_dropped_at: float | None


class DashboardIMPresenceListResponse(RootModel[tuple[DashboardIMPresenceView, ...]]):
    model_config = ConfigDict(frozen=True)


def dashboard_im_presence_view(
    presence: IMConnectionPresence,
) -> DashboardIMPresenceView:
    identity = presence.identity or IMBotIdentity()
    return DashboardIMPresenceView(
        platform=presence.platform,
        name=presence.name,
        owner_scope=presence.owner.scope,
        owner_id=presence.owner.owner_id,
        bot_name=identity.name,
        bot_avatar_url=identity.avatar_url,
        app_id=identity.app_id,
        open_url=identity.open_url,
        awaiting_first_message=presence.awaiting_first_message,
        last_received_at=presence.activity.last_received_at,
        last_drop_reason=presence.activity.last_drop_reason,
        last_dropped_at=presence.activity.last_dropped_at,
    )


class DashboardIMConnectionListResponse(
    RootModel[tuple[DashboardIMConnectionView, ...]]
):
    model_config = ConfigDict(frozen=True)


class ToolDirectoryCatalogView(RootModel[tuple[ToolDirectoryNode, ...]]):
    """The full agent-visible Tool catalog, as a permission-selectable forest.

    See ``perdura.abi.tool.directory`` for the node-identity-to-selector mapping
    an Access-surface authoring UI reads a selected node through.
    """

    model_config = ConfigDict(frozen=True)


class DashboardIMSetupContractView(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    platform: str
    display_name: str
    setup_mode: IMSetupMode
    startup_supported: bool
    fields: tuple[IMSetupField, ...] = ()
    setup_steps: tuple[IMSetupStep, ...] = ()
    known_limitations: tuple[str, ...] = ()
    ingress_mechanisms: tuple[IMIngressMechanism, ...] = ()
    inbound_supported: bool = False
    outbound_supported: bool = False
    attachment_supported: bool = False
    reply_addressable: bool = False


class DashboardIMSetupSessionStatusView(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    session_id: GatewaySessionId
    platform: str
    name: str
    state: IMSetupSessionState
    qr_content: str | None = None
    qr_artifact: str | None = None
    expire_at: int | None = None
    message: str = ""
    recovery_code: str | None = None


class DashboardIMTestResultView(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    ok: bool
    platform: str
    name: str
    message: str
    recovery_code: str | None = None
    session_id: GatewaySessionId | None = None
    state: str | None = None


class IMSetupRequest(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    platform: str
    enabled: bool = False
    name: str = "main"
    fields: dict[str, str] = Field(default_factory=dict, exclude=True)
    secret_refs: dict[str, str] = Field(default_factory=dict)


class IMTestResponse(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    ok: bool
    platform: str
    name: str
    message: str
    guide: str = ""
    recovery_code: str = ""
    session_id: GatewaySessionId | None = None
    state: IMSetupSessionState | None = None


def dashboard_im_setup_contract_view(
    contract: IMSetupContract,
) -> DashboardIMSetupContractView:
    return DashboardIMSetupContractView(
        platform=contract.platform,
        display_name=contract.display_name,
        setup_mode=contract.setup_mode,
        startup_supported=contract.startup_supported,
        fields=contract.fields,
        setup_steps=contract.setup_steps,
        known_limitations=contract.known_limitations,
        ingress_mechanisms=contract.ingress_mechanisms,
        inbound_supported=contract.inbound_supported,
        outbound_supported=contract.outbound_supported,
        attachment_supported=contract.attachment_supported,
        reply_addressable=contract.reply_addressable,
    )


def dashboard_im_setup_session_status_view(
    status: IMSetupSessionStatus,
) -> DashboardIMSetupSessionStatusView:
    return DashboardIMSetupSessionStatusView(
        session_id=status.session_id,
        platform=status.platform,
        name=status.name,
        state=status.state,
        qr_content=status.qr_content,
        qr_artifact=status.qr_artifact,
        expire_at=status.expire_at,
        message=status.message,
        recovery_code=status.recovery_code or None,
    )


def dashboard_im_test_result_view(
    response: IMTestResponse,
) -> DashboardIMTestResultView:
    return DashboardIMTestResultView(
        ok=response.ok,
        platform=response.platform,
        name=response.name,
        message=response.message,
        recovery_code=response.recovery_code or None,
        session_id=response.session_id,
        state=response.state.value if response.state is not None else None,
    )


class PluginAssetContent(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    content: bytes
    media_type: str | None
    command_app: bool = False
    own_page: bool = False


class PluginAdmissionReceipt(BaseModel):
    """What one Catalog admission tells its caller, whichever entry point ran it.

    Display only: the admitted fact is the committed Command and the Catalog
    state it produces, never this value.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: PluginName
    version: PluginVersion
    content_digest: PluginContentDigest
    artifact_location: PluginArtifactLocation
    status: PluginAdmissionStatus
    warnings: tuple[str, ...] = ()


class PluginExternalImportItem(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    candidate_id: PluginExternalCandidateId
    receipt: PluginAdmissionReceipt | None = None
    error: str | None = None


class PluginExternalImportResponse(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    results: tuple[PluginExternalImportItem, ...]


class DashboardPluginPackageExport(BaseModel):
    """One exact Catalog package rendered as its canonical transport archive."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: PluginName
    version: PluginVersion
    content_digest: PluginContentDigest
    filename: str
    content: bytes


__all__ = [
    "DashboardBrowserConfigValuesView",
    "DashboardBrowserPluginConfigView",
    "DashboardGenericPluginConfigView",
    "DashboardIMConfigValuesView",
    "DashboardIMConnectionListResponse",
    "DashboardIMConnectionView",
    "DashboardIMPluginConfigView",
    "DashboardIMRuntimeProfileView",
    "DashboardIMRuntimeView",
    "DashboardIMSetupContractView",
    "DashboardIMSetupSessionStatusView",
    "DashboardIMTestResultView",
    "DashboardMcpConfigValuesView",
    "DashboardMcpPluginConfigView",
    "DashboardPluginCatalogFamilyView",
    "DashboardPluginCatalogVersionView",
    "DashboardPluginCatalogView",
    "DashboardPluginConfigFieldView",
    "DashboardPluginConfigView",
    "DashboardPluginDataPlaneContributionView",
    "DashboardPluginDataPlanePathView",
    "DashboardPluginDataPlaneView",
    "DashboardPluginDependencyView",
    "DashboardPluginDetailView",
    "DashboardPluginFileEntryView",
    "DashboardPluginHookView",
    "DashboardPluginMcpServerView",
    "DashboardPluginMemoryView",
    "DashboardPluginMessageGuideView",
    "DashboardPluginOptionsCatalogView",
    "DashboardPluginPackageExport",
    "DashboardPluginPortListView",
    "DashboardPluginPortView",
    "DashboardPluginProviderCapabilityView",
    "DashboardPluginProviderView",
    "DashboardPluginSkillDetailView",
    "DashboardWebSearchConfigValuesView",
    "DashboardWebSearchPluginConfigView",
    "IMSetupRequest",
    "IMTestResponse",
    "PluginActivatedView",
    "PluginAdmissionReceipt",
    "PluginAdmissionStatus",
    "PluginArtifactLocation",
    "PluginAssetContent",
    "PluginBindingLoadState",
    "PluginBindingView",
    "PluginBindingsView",
    "PluginCatalogFamilyView",
    "PluginCatalogVersionView",
    "PluginCatalogView",
    "PluginDeactivatedView",
    "PluginDependencyInstallStage",
    "PluginDependencyState",
    "PluginExternalCandidateId",
    "PluginExternalCandidateKind",
    "PluginExternalCandidateReason",
    "PluginExternalCandidateStatus",
    "PluginExternalCandidateView",
    "PluginExternalCandidatesView",
    "PluginExternalComponentKind",
    "PluginExternalContentsView",
    "PluginExternalDroppedComponent",
    "PluginExternalDroppedKind",
    "PluginExternalImportItem",
    "PluginExternalImportRequest",
    "PluginExternalImportResponse",
    "PluginExternalKeptComponent",
    "PluginExternalSource",
    "PluginExternalSourceStatusView",
    "PluginFamilyRemovalAbsentRefusal",
    "PluginFamilyRemovalBlockedRefusal",
    "PluginFamilyRemovalBlockedVersion",
    "PluginFamilyRemovalRefusal",
    "PluginFamilyRemovalRefusalKind",
    "PluginFamilyRemovalResultView",
    "PluginInferenceReference",
    "PluginMutationState",
    "PluginOwnerReference",
    "PluginPackageReference",
    "PluginRemovalAbsentRefusal",
    "PluginRemovalBoundRefusal",
    "PluginRemovalBuiltinRefusal",
    "PluginRemovalDependencyRefusal",
    "PluginRemovalRefusal",
    "PluginRemovalRefusalKind",
    "PluginRemovalResultView",
    "PluginRemovalSkillPinnedRefusal",
    "PluginSkillReference",
    "dashboard_im_setup_contract_view",
    "dashboard_im_setup_session_status_view",
    "dashboard_im_test_result_view",
]
