import type {
  OwnerScopeKind,
  PluginBindingLoadStateOutput,
  PluginConfigStateOutput,
  PluginExternalCandidateKindOutput,
  PluginExternalCandidateReasonOutput,
  PluginExternalComponentKindOutput,
  PluginExternalDroppedKindOutput,
  PluginExternalCandidateStatusOutput,
  PluginSurface,
} from "@/generated/ui/schemas";

export const plugins = {
  builtinNames: { claudeCode: "Claude Code", email: "Email", feishu: "Feishu / Lark", im: "Messaging" },
  settings: {noneAvailable: "No plugins available", noneAvailableHelp: "Browse the instance catalog to import a plugin, then return here to choose its version.", browseCatalog: "Browse plugin catalog", "boundVersion": "Selected version {version}", "notBound": "Not bound in this work", "instanceTitle": "Instance plugins", "instanceNote": "These settings apply to every workspace unless one sets its own.", "contextTitle": "Plugins for this work", "contextHelp": "Choose the versions and configuration used by this work.", "frozenHelp": "These plugin bindings and configuration were frozen when this run was admitted."},
  catalog: {
    noneInstalled: "No plugins installed",
    noneInstalledHelp: "Import a plugin package to make it available here.",
    clearFilters: "Clear filters",
    clearSearch: "Clear search",
    empty: "No plugins match the current filters.",
    import: "Browse plugins",
    importHint: "Search trusted plugin sources, or upload a local .zip archive, to add to the Instance catalog",
    listAria: "Plugin list",
    loading: "Loading Plugin Catalog",
    noSurfaces: "No surfaces",
    retry: "Retry",
    searchAria: "Search plugins",
    searchPlaceholder: "Search by name, description, or surface",
    version: "v{version}",
  },
  externalImport: {
    alreadyImported: "Already imported",
    allKinds: "All kinds",
    allSources: "All sources",
    candidateVersion: "v{version}",
    checkedAtImport: "Checked at import",
    chooseZip: "Choose ZIP",
    claudeCode: "Claude Code",
    clearSearch: "Clear search",
    clearVisible: "Clear visible",
    close: "Close",
    codex: "Codex",
    filterKind: "Filter candidate kind",
    importSelected: "Import selected",
    importSource: "Import source",
    importTitle: "Add plugins",
    importResultsTitle: "Import results",
    done: "Done",
    importFailed: "Import failed.",
    failed: "Failed",
    importZip: "Import ZIP",
    imported: "Imported",
    importing: "Importing…",
    // Every configured source -- installed CLI inventories and both official
    // GitHub marketplaces -- is always searched together; `kind` badges tell
    // the two apart on each row
    // rather than the tab itself implying "installed only".
    kindInstalled: "Installed",
    kindMarketplacePackage: "Marketplace",
    noCandidates: "No plugins found.",
    normalized: "Normalized: {warnings}",
    ready: "Ready",
    rescan: "Rescan",
    scanning: "Scanning…",
    scanningCandidates: "Scanning plugins…",
    searchPlugins: "Search plugins",
    selected: "{count} selected",
    selectReady: "Select ready",
    sourceUnavailable: "{source} · unavailable",
    sourcePending: "{source} · scanning…",
    sourceCount: "{source} · {count}",
    unavailable: "Unavailable",
    unsupported: "Unsupported",
    // Answers what installing this brings rather than naming the archive
    // format: the reader does not care that the artifact on disk is a .zip, only
    // that it gives the agent new tools, skills, or other capabilities.
    uploadLede:
      "Import a plugin archive from your computer to give the agent the tools, skills, or other capabilities it declares.",
    uploadZip: "Upload ZIP",
    disabled: "Disabled",
    filterSource: "Filter plugin source",
    // Why a plugin cannot be selected, shown on its row.
    reasonUnsupportedSourceKind: "Distributed in a format that cannot be imported (for example npm).",
    reasonUnsupportedSourceHost: "Hosted outside GitHub, so it cannot be imported.",
    reasonUnsafeSourcePath: "Its marketplace entry points outside its own repository.",
    reasonInvalidSource: "Its marketplace entry does not say where the plugin is.",
    reasonDisabledInVendor: "Disabled in the app it is installed in. Enable it there to import it.",
    // The detail view opened from a row.
    detailAria: "Plugin details",
    detailBack: "Back to list",
    detailVersion: "Version",
    detailVersionUnknown: "Known once it is read",
    detailAuthor: "Author",
    detailHomepage: "Homepage",
    detailRepository: "Repository",
    detailCategory: "Category",
    detailSourcePath: "Folder",
    detailOrigin: "Found in",
    detailSelect: "Select for import",
    detailDeselect: "Remove from selection",
    checkContents: "Check contents",
    checkingContents: "Reading the plugin…",
    contentsHelp: "Reads the plugin without importing it, and lists what an import keeps and what it leaves out.",
    contentsKept: "Kept on import",
    contentsDropped: "Left out on import",
    contentsNothingKept: "Nothing in this plugin is kept.",
    contentsNothingDropped: "Nothing is left out.",
    componentSkill: "Skills",
    componentCommand: "Commands",
    componentMcpServer: "MCP servers",
    droppedAgents: "Agents",
    droppedHooks: "Hooks",
    droppedLsp: "Language servers",
    droppedMonitors: "Monitors",
    droppedBin: "Executables",
    droppedWorkflows: "Workflows",
    droppedOutputStyles: "Output styles",
    droppedThemes: "Themes",
    droppedSettings: "Settings",
    droppedChannels: "Channels",
    droppedApps: "Apps",
    droppedMcpServer: "MCP servers in an unsupported form",
    droppedOther: "Other parts",
  },
  filters: {
    all: "All",
    artifactLocationBuiltin: "Built-in",
    artifactLocationCatalog: "Imported",
    disabled: "Disabled",
    needsAttention: "Needs action",
    status: "Status",
    typeIm: "IM",
    typeInterface: "Interface",
    typeModelServices: "Model services",
    typeOther: "Other",
    typeSkills: "Skills",
    typeTools: "Tools",
    toolbarAria: "Plugin catalog search and filters",
  },
  scope: {
    // Sole translation point between the code vocabulary and the product vocabulary.
    instance: "Instance",
    context: "Context",
  },
  // The one place a Plugin surface is spelled for a reader. The catalog filter,
  // the detail header fact line, and the detail body section all resolve here,
  // keyed by the PluginSurface member itself. A surface has a name and, for when
  // the runtime cannot fill what the package declared, a diagnosis. It has no
  // slot for a sentence explaining what the surface is: the name says that.
  surface: {
    tool: {
      name: "Tools",
      unavailable: "This version declares tools, but the loaded Registry reports none for it here.",
    },
    skill: {
      name: "Skills",
      unavailable: "This version declares skills, but the Plugin archive lists none for it here.",
    },
    memory: {
      name: "Memory",
      unavailable:
        "This version declares a memory runtime, but the loaded Registry reports none for it here.",
    },
    data_plane: {
      name: "Data plane",
      unavailable:
        "This version declares data plane contributions, but the loaded Registry reports none for it here.",
    },
    message_guide: {
      name: "Messages",
      unavailable:
        "This version declares message contributions, but the loaded Registry reports none for it here.",
    },
    hook: {
      name: "Hooks",
      unavailable: "This version declares hooks, but the loaded Registry reports none for it here.",
    },
    provider: {
      name: "Providers",
      unavailable: "This version declares providers, but the loaded Registry reports none for it here.",
    },
    im: {
      name: "IM",
      unavailable: "This version declares IM, but no profile is configured for it here.",
    },
    ui: {
      name: "UI",
      unavailable: "This version declares a UI, but its manifest carries no dashboard for it here.",
    },
    port: {
      name: "Ports",
      unavailable: "This version declares ports, but the backend reports none for it here.",
    },
    config: {
      name: "Configuration fields",
      unavailable:
        "This version declares configuration fields, but the configuration section reports none for it here.",
    },
    filesystem_plane: {
      name: "Filesystem plane",
      unavailable:
        "This version declares a filesystem plane, but the Plugin archive lists no source for it here.",
    },
  },
  removal: {
    ownerContext: "work {contextId}",
    contextSkillReference: "Skill {skill} in work {contextId}",
    refusedAbsent: "That version is no longer installed on this backend.",
    refusedBuiltin: "Built-in Plugins ship with the backend and cannot be removed.",
    refusedBound: "Still in use by {owners}. Deactivate it there first.",
    refusedSkillPinned: "Pinned by running skills: {references}. Wait for them to finish.",
    refusedDependency: "Other installed Plugins depend on it: {dependents}.",
    familyAbsent: "This Plugin has no installed versions to delete.",
    familyBlocked: "Some versions cannot be removed — {items}",
    familyBlockedItem: "v{version}: {reason}",
    ownerInstance: "the backend",
    pluginReference: "{name} {version}",
  },
  imSessionState: {
    starting: "Starting",
    waiting_for_scan: "Waiting for scan",
    waiting_for_user_input: "Waiting for input",
    waiting_for_external_verification: "Waiting for verification",
    ready: "Ready",
    completed: "Connected",
    expired: "Expired",
    failed: "Failed",
    cancelled: "Cancelled",
  },
  dependencies: {
    title: "Dependencies",
    missing: "This plugin needs {requirements}, which is not installed.",
    restarts: "Perdura downloads it and restarts when running code has ended. Code still running after 10 minutes is interrupted, and the Agent is told what stopped.",
    install: "Install",
    installing: "Downloading and installing packages…",
    provisioning: "Downloading the browser…",
    restarting: "Installed. Restarting Perdura when running code has ended (after 10 minutes at the latest)…",
    installed: "{requirements} is installed. The plugin is ready to use.",
    failed: "{requirements} could not be installed.",
    retry: "Try again",
    cancel: "Cancel",
  },
  detail: {
    useConnection: "Use this connection",
    connectionNotLoggedIn: "Not logged in",
    connectionLoggedIn: "Logged in as {account}",
    connectionAdvanced: "Advanced",

    requiredField: "Required",
    refusedTitle: "This version cannot be used",
    refusedBody: "This Perdura version no longer accepts the package it stored, so it is not loaded or enabled anywhere. Delete it and build or install it again.",
    refusedReason: "Reason",
    configurationRefusedTitle: "The saved configuration is not in use",
    configurationRefusedBody: "This Perdura version does not accept the configuration saved for this Plugin. The saved values are kept below. Configure the Plugin again to use it.",
    refusedStatus: "Cannot be used",
    packageDetails: "Package details",
    technicalDetails: "Technical details",
    enable: "Enable",
    actions: "Actions",
    uiWorkOwnerHelp: "Choose work to inspect applications actually bound to this version. Applications run within that work’s permissions.",
    uiChooseWork: "Choose work",
    uiNoWorkApplication: "This work has no available application bound to this version.",
    back: "Back",
    stateEnabled: "Enabled",
    stateDisabled: "Disabled",
    stateNotEnabled: "Not enabled",
    stateInheritedGlobal: "Inherited from global settings",
    stateInheritedParent: "Inherited from the parent workspace",
    useInWorkspace: "Use {name} in this workspace",
    activationAndVersion: "Activation & version",
    versionColumn: "Version",
    unbindHere: "Unbind here",
    coreLabel: "Core",
    coreHelp: "Required for Perdura to run; always enabled",
    inheritedFromScope: "Inherited from {scope}",
    runtimeState: "{load} · {config}",
    loadStateLoaded: "Loaded",
    loadStateFailed: "Failed to load",
    loadStateNotLoaded: "Not loaded",
    configStateReady: "Configured",
    configStateRequired: "Configuration required",
    switchVersionTitle: "Switch bound version",
    switchVersionConfirm: "Switch and clear configuration",
    switchVersionDetail:
      "Switching {scope} from v{from} to v{to} replaces the binding and clears the configuration saved for this scope. This cannot be undone.",
    browserBackend: "Backend",
    browserHeadless: "Run headless",
    pluginConfiguration: "Plugin configuration",
    noConfigurableFields: "This plugin declares no configuration fields.",
    setAtThisScope: "Set here",
    storedValuePresent: "Stored value present",
    entryRemovedHere: "Removed at this scope",
    removeInheritedEntry: "Do not apply {name} here",
    restoreInheritedEntry: "Apply {name} here again",
    imInheritedSummary: "Inherited connection, {state}.",
    mcpInheritedSummary: "{transport} · {command}",
    configurationLoading: "Loading plugin configuration",
    configurationSaveFailed: "The {name} configuration at {scope} scope could not be saved.",
    configuredKeys: "Configured keys: {keys}",
    connectTimeout: "Connect timeout (ms)",
    enabled: "Enabled",
    disabled: "Disabled",
    startQrLogin: "Start QR login",
    startingQrLogin: "Starting…",
    loginQrAlt: "{name} login QR code",
    export: "Export",
    exportAria: "Export the {name} {version} Plugin archive",
    exportFailed: "The Plugin archive could not be exported.",
    exportHint:
      "Downloads the canonical Plugin archive. Configuration and binding state are not included.",
    exporting: "Exporting…",
    delete: "Delete",
    deleteAria: "Delete every installed version of {name} from the backend",
    deleteConfirmTitle: "Delete this Plugin?",
    deleteConfirmDetail:
      "Deleting {name} uninstalls every one of its versions from the backend. This cannot be undone.",
    deleteConfirm: "Delete",
    deleting: "Deleting…",
    deleteVersionAria: "Delete {name} version {version}",
    deleteVersionConfirmTitle: "Delete this version?",
    deleteVersionConfirmDetail:
      "Deleting {name} v{version} removes it from the backend for every scope. This cannot be undone.",
    deleteVersionConfirm: "Delete version",
    searchRouteApi: "API",
    filteredEmpty: "Select a visible plugin family to inspect its detail.",
    loadingIMContract: "Loading IM contract…",
    imSessionStreamFailed:
      "The {name} IM sign-in stream never opened. Start the QR sign-in again.",
    mcpAddEntry: "Add {label} entry",
    mcpAddServer: "Add MCP server",
    mcpAuthorization: "Remote MCP authorization",
    mcpAuthorizationDenied: "Authorization denied",
    mcpAuthorizationRequired: "Authorization required",
    mcpAuthorizationStarted: "Authorization started. Open the link to continue.",
    mcpAuthorized: "Authorized",
    mcpAuthorize: "Authorize",
    mcpAuthorizing: "Starting…",
    mcpClientId: "Client ID",
    mcpClientIdMetadata: "Client ID Metadata Document",
    mcpClientIdMetadataPlaceholder: "https://client.example/.well-known/oauth-client",
    mcpClientIdRequired: "Enter a client ID or metadata document.",
    mcpOpenAuthorization: "Open authorization",
    mcpRefresh: "Refresh grant",
    mcpRefreshing: "Refreshing…",
    mcpScopeStepUp: "Request more scopes",
    mcpScopeStepUpSending: "Requesting…",
    mcpScopes: "Scopes",
    mcpScopesPlaceholder: "issues:read",
    mcpServerEndpoint: "{transport} · {url}",
    mcpKey: "Key",
    mcpName: "Name",
    mcpCommand: "Command",
    mcpRemoveEntry: "Remove {label} {key}",
    mcpRemoveServer: "Remove server {name}",
    mcpSecretReference: "Secret reference", // pragma: allowlist secret
    mcpText: "Text",
    mcpTransport: "Transport",
    mcpValue: "Value",
    mcpValueType: "Value type",
    noMcpServers: "No MCP servers.",
    noIMProfiles: "No IM profiles are configured.",
    imPresenceTitle: "Connection",
    imPresenceAppId: "App ID",
    imPresenceRefused: "Not connected. No messages arrive until this is changed:",
    imPresenceAwaiting: "Waiting for a first message. Write to this bot — a bot of another app does not reach this connection.",
    imPresenceOpen: "Open in Feishu",
    imPresenceQrAlt: "QR code that opens a chat with {name}",
    imPresenceLastReceived: "Last event received",
    imPresenceNothingReceived: "Nothing received yet",
    imPresenceLastDrop: "Last discarded event",
    notActive: "Not active in this scope",
    none: "None",
    refreshQr: "Refresh QR",
    arguments: "Arguments",
    addIMProfile: "Add IM profile",
    save: "Save configuration",
    saving: "Saving…",
    sectionMessageDefinitions: "Message definitions",
    sectionNestedModels: "Field types",
    enumMembers: "Members",
    sectionPythonDependencies: "Python dependencies",
    sectionPluginDependencies: "Plugin dependencies",
    sectionHandles: "Handles",
    capabilities: "Capabilities",
    capabilitiesReadonly: "Defined by version {version}",
    capabilitiesEmpty: "This Plugin declares no capabilities or runtime contributions.",
    requirements: "Requirements",
    surfaceJumpAria: "Jump to the {surface} section",
    handleProtocols: "Protocols",
    handleMethods: "Methods",
    handleCreatedBy: "Created by {tools}.",
    toolCreatesHandle: "Creates the {handle} Handle shown below.",
    notInAgentPrompt: "Not in agent prompt",
    skillFileCount: "{count} files",
    providerCapabilityCount: "{count} capabilities",
    fieldRequired: "Required",
    fieldOptional: "Optional",
    supported: "Supported",
    notSupported: "Not supported",
    messageGuideTrigger: "Runs when {target} reaches the agent",
    messageGuideNeverRuns: "Never runs: no agent is given {target}",
    messageGuideContributor: "Contributed by {contributor}",
    uiIsApp: "App",
    portAuthMode: "Authentication",
    portScope: "Scope",
    portActivation: "Activation",
    portInputSchema: "Declared input schema",
    portOutputSchema: "Declared output schema",
    portSchemaRefNote:
      "Schema references are names their author wrote. No registry resolves them, so no schema can be shown here.",
    portIMCapabilities: "IM capabilities",
    portAuthHostBridgeToken: "Host bridge token",
    portAuthAccess: "Backend access",
    portAuthInternal: "Internal only",
    portScopeInstance: "Instance",
    portActivationRequired: "Requires an active binding",
    portActivationSystem: "Always available",
    portIMInbound: "Inbound",
    portIMOutbound: "Outbound",
    portIMAttachment: "Attachments",
    portIMReplyAddressable: "Addressable replies",
    imIngressWebhook: "Webhook",
    imIngressPolling: "Polling",
    imIngressLongLivedStream: "Long-lived stream",
    imIngressCron: "Cron",
    imIngressImapIdle: "IMAP IDLE",
    imIngressFileWatch: "File watch",
    providerNames: "Provider names",
    providerCatalogNames: "Catalog provider names",
    providerTokenizer: "Tokenizer",
    providerCredentialMode: "Credentials",
    providerAuthLabel: "Auth label",
    providerAuthCopy: "Auth copy",
    providerRequiresApiKey: "Requires an API key", // pragma: allowlist secret
    providerAcceptsAuthFile: "Accepts an auth file",
    providerAccountUsage: "Account usage",
    providerLoginHint: "Login hint",
    providerQuickSetupHint: "Quick setup hint",
    providerMedia: "Media",
    providerMediaCapability: "{model}: accepts {accepts}, produces {produces}",
    providerPromptCache: "Prompt cache",
    providerDebugBaseUrl: "Debug base URL",
    providerDebugRequestPath: "Debug request path",
    providerServerSideSearch: "Server-side search",
    providerModelListing: "Model listing",
    providerAuthStatus: "Auth status",
    credentialModeApiKey: "API key", // pragma: allowlist secret
    credentialModeLocalSubscription: "Local subscription",
    accountUsageNone: "Not reported",
    accountUsageApiKey: "Through the API key", // pragma: allowlist secret
    accountUsageLocalSubscription: "Through the local subscription",
    artifactScopePerContext: "Per Context",
    artifactScopePerRun: "Per Run",
    dataPlaneSourcePaths: "Read from files",
    dataPlaneSourceProvider: "Computed for each model call",
    dataPlaneRootContextShared: "Context shared directory",
    dataPlaneRootRunWorkdir: "Run working directory",
    portsLoading: "Loading declared ports",
    portsError: "Could not load the declared ports.",
    hookPhasePreUse: "Before {tools}",
    hookPhasePostUse: "After {tools}",
    lifecycleResource: "Resource lifecycle",
    lifecycleDurableControl: "Durable control",
    lifecycleLogicalView: "Logical view",
    protocolAsyncResult: "Async result",
    protocolCancellable: "Cancellable",
    protocolObservable: "Observable",
    protocolHistorical: "Historical",
    protocolMessageEndpoint: "Message endpoint",
    protocolInteractionEndpoint: "Interaction endpoint",
    protocolReplyAnchor: "Reply anchor",
    protocolSession: "Session",
    whenToUse: "When to use",
    entrypoint: "Entrypoint",
    schemaVersion: "schema v{version}",
    detailLoading: "Loading plugin detail",
    detailError: "Could not load plugin detail.",
    // What the capabilities region states when the detail query has failed
    // without carrying a failure value to state — a paused request, most often
    // an offline reader. It stands where a rejection's own message would.
    detailUnavailable: "The plugin detail did not arrive, and the request stated no reason.",
    skillFileLoading: "Loading file…",
    skillFileError: "Could not load this file.",
    filesystemSourceToTarget: "{source} → {target}",
    dependencyOptional: "optional",
  },
} as const;

const SCOPE_LABEL_KEYS = {
  instance: "plugins.scope.instance",
  context: "plugins.scope.context",
} as const;

/** The only mapping from a scope identifier to the word a user reads. */
export function pluginScopeLabelKey(scope: OwnerScopeKind) {
  return SCOPE_LABEL_KEYS[scope];
}

// The only mapping from a raw runtime-state identifier to readable copy, so no
// surface prints the bare enum member (`loaded`, `not_required`) to a user.
const LOAD_STATE_LABEL_KEYS = {
  loaded: "plugins.detail.loadStateLoaded",
  failed: "plugins.detail.loadStateFailed",
  not_loaded: "plugins.detail.loadStateNotLoaded",
} as const;

// `not_required` reads as nothing at all: a requirement that does not exist is
// stated by the clause being absent, and a page that spends a clause saying so
// costs a reader the same attention as one that says something.
const CONFIG_STATE_LABEL_KEYS = {
  not_required: null,
  ready: "plugins.detail.configStateReady",
  required: "plugins.detail.configStateRequired",
} as const;

export function pluginLoadStateLabelKey(state: PluginBindingLoadStateOutput) {
  return LOAD_STATE_LABEL_KEYS[state];
}

export function pluginConfigStateLabelKey(state: PluginConfigStateOutput) {
  return CONFIG_STATE_LABEL_KEYS[state];
}

// A surface's two copy slots are addressed by the enum member itself, so a new
// member is a type error here rather than a missing label at runtime.
export function pluginSurfaceNameKey(surface: PluginSurface) {
  return `plugins.surface.${surface}.name` as const;
}

export function pluginSurfaceUnavailableKey(surface: PluginSurface) {
  return `plugins.surface.${surface}.unavailable` as const;
}

// The only mapping from an external Plugin candidate's `kind` to readable
// copy. Indexing with the full `PluginExternalCandidateKindOutput` union
// requires every member to be present here, so a new `kind` value is a type
// error at this one spelling point rather than a missing badge label.
const CANDIDATE_KIND_LABEL_KEYS = {
  installed: "plugins.externalImport.kindInstalled",
  marketplace_package: "plugins.externalImport.kindMarketplacePackage",
} as const;

export function candidateKindLabelKey(kind: PluginExternalCandidateKindOutput) {
  return CANDIDATE_KIND_LABEL_KEYS[kind];
}

// The only mapping from an external Plugin candidate's `status` to readable
// copy, exhaustive over `PluginExternalCandidateStatusOutput` for the same
// reason as `CANDIDATE_KIND_LABEL_KEYS` above -- including `unsupported`,
// which previously had no label at all and silently fell through to `Ready`.
const CANDIDATE_STATUS_LABEL_KEYS = {
  ready: "plugins.externalImport.ready",
  disabled: "plugins.externalImport.disabled",
  unavailable: "plugins.externalImport.unavailable",
  already_imported: "plugins.externalImport.alreadyImported",
  unsupported: "plugins.externalImport.unsupported",
  checked_at_import: "plugins.externalImport.checkedAtImport",
} as const;

export function candidateStatusLabelKey(status: PluginExternalCandidateStatusOutput) {
  return CANDIDATE_STATUS_LABEL_KEYS[status];
}

// Reason keys, exhaustive over the candidate reasons for the same reason as
// the status keys above.
const CANDIDATE_REASON_LABEL_KEYS = {
  unsupported_source_kind: "plugins.externalImport.reasonUnsupportedSourceKind",
  unsupported_source_host: "plugins.externalImport.reasonUnsupportedSourceHost",
  unsafe_source_path: "plugins.externalImport.reasonUnsafeSourcePath",
  invalid_source: "plugins.externalImport.reasonInvalidSource",
  disabled_in_vendor: "plugins.externalImport.reasonDisabledInVendor",
} as const;

export function candidateReasonLabelKey(reason: PluginExternalCandidateReasonOutput) {
  return CANDIDATE_REASON_LABEL_KEYS[reason];
}

const KEPT_COMPONENT_LABEL_KEYS = {
  skill: "plugins.externalImport.componentSkill",
  command: "plugins.externalImport.componentCommand",
  mcp_server: "plugins.externalImport.componentMcpServer",
} as const;

export function keptComponentLabelKey(kind: PluginExternalComponentKindOutput) {
  return KEPT_COMPONENT_LABEL_KEYS[kind];
}

const DROPPED_COMPONENT_LABEL_KEYS = {
  agents: "plugins.externalImport.droppedAgents",
  hooks: "plugins.externalImport.droppedHooks",
  lsp: "plugins.externalImport.droppedLsp",
  monitors: "plugins.externalImport.droppedMonitors",
  bin: "plugins.externalImport.droppedBin",
  workflows: "plugins.externalImport.droppedWorkflows",
  output_styles: "plugins.externalImport.droppedOutputStyles",
  themes: "plugins.externalImport.droppedThemes",
  settings: "plugins.externalImport.droppedSettings",
  channels: "plugins.externalImport.droppedChannels",
  apps: "plugins.externalImport.droppedApps",
  mcp_server: "plugins.externalImport.droppedMcpServer",
  other: "plugins.externalImport.droppedOther",
} as const;

export function droppedComponentLabelKey(kind: PluginExternalDroppedKindOutput) {
  return DROPPED_COMPONENT_LABEL_KEYS[kind];
}
