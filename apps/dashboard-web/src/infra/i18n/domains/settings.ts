// UI copy for the settings domain. Keep keys grouped by component/section; values are
// plain strings with {param} placeholders (no concatenation) — see infra/i18n/t.ts.
export const settings = {
  language: {
    rowLabel: "Display language",
    selectAriaLabel: "Display language",
  },
  builtIn: {
    surfaces: {
      general: "General",
      permissions: "Permissions",
      connection: "Connection",
      execution: "Execution",
      models: "Models",
      secrets: "Secrets", // pragma: allowlist secret
    },
    groups: {
      diagnosticsCapture: "Diagnostics capture",
      setupEntry: "Initial setup",
      productUpdates: "Update",
      connections: "Connection",
      profile: "Profile",
      notificationPreferences: "Notification preferences",
      systemPaths: "Paths",
      inference: "Model calls",
      context: "Context and retries",
      subagents: "Sub-agents",
      policy: "Permissions",
      defaultModel: "Default model",
      modelRegistry: "Model registry",
      addSecret: "Add secret", // pragma: allowlist secret
      storedSecrets: "Stored secrets", // pragma: allowlist secret
    },
    fields: {
      diagnosticsTraceEnabled: {title: "Record execution traces", description: ""},
      diagnosticsRetentionMaxTraces: {title: "Retained traces", description: ""},
      diagnosticsEvaluationPreset: {title: "Evaluation capture", description: "Capture additional evidence for evaluation."},
      userTimezone: {
        title: "User timezone",
        description: "",
      },
      interactionPopup: {
        title: "System notification",
        description: "Notify when Perdura needs your decision or sends you an alert.",
      },
      interactionSound: {
        title: "Notification sound",
        description: "",
      },
      defaultModel: {
        title: "Default model",
        description: "",
      },
      modelRegistry: {
        title: "Model registry",
        description: "",
      },
      temperature: {
        title: "Response variation",
        description:
          "Lower is steadier, higher varies more. 0 asks for the most likely answer; the effect depends on the model provider.",
      },
      seed: {
        title: "Random seed",
        description: "A fixed seed makes the same input more likely to give the same output. Not every model supports it.",
      },
      contextBudgetMeasuredFactor: {
        title: "Context budget (measured)",
        description:
          "Compact history at this fraction of measured input tokens.",
      },
      contextBudgetEstimatedFactor: {
        title: "Context budget (estimated)",
        description:
          "Compact history at this fraction of estimated prompt tokens.",
      },
      contextKeepSteps: {
        title: "Recent code kept in full",
        description: "How many recent code-history entries stay unchanged during compaction. More uses more context space.",
      },
      observationWindow: {
        title: "Recent turns retained",
        description: "Keep recent inputs, model responses and recorded observations in the prompt. More uses more context space.",
      },
      observationWindowCeiling: {
        title: "Recent-turn trimming threshold",
        description:
          "Above this count, trim to the retained-turn count. Context-space limits may trim sooner.",
      },
      retryPolicy: {
        title: "Retries",
        description: "",
      },
      sandbox: {
        title: "Sandbox",
        description: "The filesystem boundary of a run.",
      },
      approval: {
        title: "Approval",
        description: "Whether leaving the sandbox asks or is refused.",
      },
      network: {
        title: "Network",
        description: "When off, network is a leaving that follows the approval policy.",
      },
      subagentsEnabled: {
        title: "Allow sub-agents",
        description: "When off, the option to create sub-agents is hidden. Existing sub-agents stay available to contact and manage.",
      },
      alwaysAllow: {
        title: "Always allow",
        description: "Leavings that stay permitted under both approval policies.",
      },
      secretLocators: {
        title: "Secret locators",
        description: "",
      },
      repoRoot: {
        title: "Repo root",
        description: "",
      },
      instanceDirectory: {
        title: "Instance directory",
        description: "",
      },
      configPath: {
        title: "Config path",
        description: "",
      },
    },
  },
  notificationPermission: {
    arrival: {
      prompt: "A request needs you, but system notifications have not been allowed. Allow them in Settings.",
      denied: "A request needs you, but system notifications are blocked. Allow them in Settings.",
      unavailable: "A request needs you, but system notifications are not available here.",
    },
  },
  notificationCapability: {
    unavailable: "Notifications are unavailable. Use a supported browser over HTTPS or localhost, or check device settings.",
    rowLabel: "Notifications",
    stillBlocked: "Still blocked",
    authorize: "Turn on",
    recheck: "Check again",
    recovery: {
      browser: "Notifications are blocked. Allow them in the browser’s site settings, then check again.",
      safari: "Allow this site in Safari → Settings → Websites → Notifications, then check again.",
      macos: "Allow Perdura in System Settings → Notifications, then check again.",
      android: "Allow notifications in Settings → Apps → Perdura → Notifications, then check again.",
      ios: "Allow Perdura in Settings → Notifications, then check again.",
      native: "Allow Perdura in your device’s notification settings, then check again.",
    },
    readFailed: "Could not read notification availability.",
    soundPreviewFailed: "Could not preview the notification sound.",
    openSettings: "Open system notification settings",
    openSettingsOpened: "System notification settings opened. Select Perdura, then check notification access again.",
    openSettingsFailed: "Could not open notification settings. Follow the steps below, then check permission again.",
    openSettingsUnsupported: "Notification settings cannot be opened from here. Follow the steps below, then check permission again.",
  },
  fieldMetadata: {
    builtinDefaults: "builtin defaults",
    scopeSource: "{source} scope",
    setAtScope: "Set at this scope",
    useBuiltinDefault: "Use the builtin default",
    inheritParent: "Inherit from parent scope",
  },
  backendSection: {
    connections: {
      details: "Address and diagnostics",
      localAddress: "Local address",
      active: "Active",
      useBackend: "Use backend",
      addBackendLabel: "Remote address",
      addBackend: "Add backend",
      validating: "Validating…",
      remove: "Remove",
      removeBackend: "Remove backend {label}",
      empty: "No backend is connected.",
      statusChecking: "Checking",
      statusUnreachable: "Unreachable",
      statusCheckFailed: "Check failed",
      statusUnknown: "Unknown",
      statusHealthy: "Healthy",
      statusDegraded: "Degraded",
      statusFailed: "Failing checks",
    },
    access: {
      groupTitle: "Access scope",
      publicUrl: "Public URL",
      copy: "Copy",
      copied: "Copied",
      runCommand: "Run",
      scanThenAllow: "Scan with your phone, then allow it on this computer",
      qrLifetime: "This QR code works for 10 minutes.",
      pendingHeading: "Waiting for approval",
      pendingSource: "From {address}",
      pairedDevice: "This device is authorized.",
      scopeAriaLabel: "Access scope",
      localOnlyTitle: "Local only",
      localOnlyDetail: "This device",
      remoteTitle: "Anywhere",
      remoteDetail: "Phone / off-network",
      signedInAsLabel: "Signed in as",
      recheck: "Re-check",
      checking: "Checking",
      loadingLabel: "Loading remote access",
      working: "Working",
      statusUnavailable: "Server remote access status could not be loaded.",
      hostOutputLabel: "Host output",
      // The host projects which action a phase offers; naming it is the
      // Dashboard's job. Enable and disable are named by the scope switch's own
      // options, so only the actions that are not a scope choice are named here.
      actions: {
        setup: "Set up remote access",
        login: "Start sign-in",
      },
      // One sentence per RemoteAccessReasonKind. Each states the conclusion, and
      // adds the operator's next step whenever no button on this surface can
      // perform it.
      reasons: {
        clientNotInstalled: "This computer does not have anywhere access installed yet.",
        daemonNotRunning:
          "Access from anywhere is installed but not running.",
        deviceNotSignedIn: "This host is not signed in for access from anywhere.",
        daemonReady: "Access from anywhere is ready.",
        funnelAuthorizationRequired:
          "Authorize HTTPS with the link, then enable access from anywhere again.",
        deviceAuthorizationRequired:
          "Authorize this device with the sign-in link.",
        loginStartFailed: "Sign-in for access from anywhere could not be started.",
        loginFailed: "Sign-in for access from anywhere failed.",
        funnelPortConflict: "The HTTPS port is served by another target.",
        funnelStatusUnavailable: "Access-from-anywhere status could not be read.",
        funnelStatusMalformed:
          "Tailscale returned an invalid access status.",
        funnelCommandFailed: "Enabling access from anywhere failed.",
        funnelOriginNotReady:
          "Opening public access. First use may take one minute…",
        funnelOriginTimeout: "The public address did not become ready. Check your connection and try again.",
      },
      maybePublic: "This computer may still be reachable from the internet. Choose Local only to try to close access, then select Re-check.",
      publicUnconfirmed: "This computer may still be reachable from the internet. Check the mapping in Tailscale, then select Re-check.",
      connectAnotherDevice: "Connect a new device",
      openDashboardQr: "Open Perdura Dashboard",
      pairingCodeLabel: "Code {code}",
      pairingQuestion: "Does the phone show this code?",
      pendingTitle: "Allow this device?",
      allowDevice: "Allow",
      denyDevice: "Deny",
      "pairedAt": "Paired",
      "requestedAt": "Requested",
      "lastSeen": "Last authenticated",
      "deviceName": "Device name",
      "renameDevice": "Rename",
      "saveName": "Save",
      "cancelRename": "Cancel",
      "devicesLoading": "Loading authorized devices…",
      "devicesUnavailable": "Authorized devices are unavailable. Re-check the connection.",
      "currentDevice": "This device",
      devicesTitle: "Authorized devices",
      revokeDevice: "Revoke",
      noDevices: "None yet",
    },
    updates: {
      versionLabel: "Version",
      backendVersion: "Backend {version}",
      recheck: "Check for updates",
      checking: "Checking…",
      loadingLabel: "Checking for updates",
    },
    guidedUpdates: {
      unavailableDetail: "Product update summary is unavailable in this runtime.",
      openGuide: "Open update guide",
    },
  },
  modelsSection: {
    modelsHeading: "Models",
    addShort: "Add",
    addLead: "Connect with an API key or a subscription",
    setDefault: "Set as default",
    testModel: "Test",
    moreActions: "More actions",
    duplicateModel: "Duplicate as new model",
    deleteModel: "Delete",
    credentialSource: "API key",
    alertThresholdBefore: "Alert at",
    alertThresholdAfter: "%",
    alertThresholdInputAriaLabel: "Alert threshold percentage",
    alertAt: "Alert at {percent}%",
    editThreshold: "edit",
    alertThresholdHelp:
      "The sidebar's status line turns into a warning once usage reaches this percentage of your plan's quota.",

    saveRegistryFailed: "The model registry could not be saved.",
    saveDefaultModelFailed: "The default model could not be saved.",
    duplicateModelIds: "Model IDs must be unique.",
    defaultsUnavailable: "Default model metadata is unavailable.",
    scopedUnavailable: "Scoped model settings are unavailable.",
    noRegisteredModelsTitle: "No registered models.",
    storedKey: "Stored key: {ref}",
    registryUnavailable: "Model registry metadata is unavailable.",
    referencedByDefaultModel: "Currently set as the default model.",
    validation: {
      addAtLeastOneModel: "Add at least one model before saving.",
      selectDefaultModel: "Select a default model before saving.",
      everyModelNeedsId: "Every model needs an ID before saving.",
      everyModelNeedsName: "Every model needs a model name before saving.",
      everyModelNeedsProvider: "Every model needs a provider before saving.",
      defaultModelMustReferenceConfigured:
        "Default model must reference one of the configured models.",
    },
    accountUsage: {
      limits: "Account limits",
      usage: "Account usage",
      session: "Session",
      weekly: "Weekly",
      weeklyOpus: "Weekly (Opus)",
      weeklySonnet: "Weekly (Sonnet)",
      credits: "Credits balance",
      unlimited: "unlimited",
      unavailableForBackend: "Model usage is unavailable for the active backend.",
      notSupported: "The current provider does not expose account usage.",
      unknownProvider: "Unknown provider",
      needsSetup: "Needs setup",
      noWindows: "No account usage windows were returned by the provider.",
      rateLimited: "Usage is unavailable for now (too many requests). Retrying automatically.",
      temporarilyUnavailable: "Usage is unavailable for now. Retrying automatically.",
      lastReadAge: "Showing the reading from {age}.",
      unavailable: "Unavailable",
      windowShare: "{label} {percent}%",
      windowRemaining: "{label} {percent}% remaining",
      resetsRelativeTemplate: "resets {instant}",
      detailFallbackLabel: "Detail",
    },
  },
  secretsSection: {
    keyAriaLabel: "Secret key",
    valueAriaLabel: "Secret value",
    keyPlaceholder: "OPENAI_API_KEY",
    valuePlaceholder: "Paste secret value",
    adding: "Adding",
    addSecret: "Add secret", // pragma: allowlist secret
    addUnavailableReadOnly:
      "This configuration is read only. Its secret bindings can be inspected but not changed.",
    noSecrets: "No secrets configured.", // pragma: allowlist secret
    configured: "configured",
    notSet: "not set",
    deleteButton: "Delete",
    disableButton: "Disable here",
    inheritButton: "Inherit",
    scopedUnavailable: "Scoped secret settings are unavailable.",
  },
  scopedSection: {
    retrySave: "Retry save",
    reloadSettings: "Reload settings and discard draft",
    restartRequired: "New values take effect the next time Perdura starts.",
    restartTag: "After restart",
    saveFailed: "{label} could not be saved.",
    retryControls: {
      maxAttempts: "Max retries",
      waitMin: "Initial wait",
      waitMax: "Max wait",
      waitMultiplier: "Backoff",
    },
  },
  permissions: {
    title: "Permissions",
    presets: {
      auto: "Workspace writable",
      readOnly: "Read-only",
      unattended: "Unattended",
      fullAccess: "Full access",
    },
    sandboxLabel: "Sandbox",
    approvalLabel: "Approval",
    sandbox: {
      readOnly: "Read-only",
      workspaceWrite: "Workspace write",
      fullAccess: "Full access",
    },
    approval: {
      onRequest: "On request",
      never: "Never",
    },
    network: "Network",
    networkHelp: "When network is off, network access requires authorization; without applicable authorization, it prompts you or is refused outright according to the current approval setting.",
    presetsHelp: "Workspace writable: can read unprotected paths and write to the workspace and other sandbox-writable locations; asks you when an out-of-bounds operation has no applicable authorization. Read-only: can read unprotected paths; except in sandbox-writable locations such as the Agent private directory and temporary directories, asks you when a write or other out-of-bounds operation has no applicable authorization. Unattended: can read unprotected paths and write to the workspace and other sandbox-writable locations; refuses an out-of-bounds operation outright, without asking, when it has no applicable authorization. Full access: file reads and writes are not restricted by sandbox paths; running commands outside the sandbox, installing or enabling plugins, and network access while network is off are still refused outright, without asking, when there is no applicable authorization.",
    alwaysAllow: "Permanently allowed actions",
    alwaysAllowHelp: "Actions beyond the workspace that you chose \"Always allow\" for on an approval card are listed here. They are allowed straight away whatever the approval policy is, and you can revoke them at any time.",
    alwaysAllowEmpty: "No actions are permanently allowed yet.",
    escalationKind: {
      "write-outside": "Write outside the workspace",
      "read-protected": "Read a protected path",
      "shell-external": "Run a command outside the sandbox",
      "plugin-change": "Install or enable a plugin",
      network: "Access a network address",
    },
    revoke: "Revoke",
  },
  readOnlySummary: {
    secretConfigured: "Configured", // pragma: allowlist secret
    secretNotConfigured: "Not configured", // pragma: allowlist secret
  },
  routeView: {
    backToSections: "Settings",
    loadingSettings: "Loading settings…",
    settingsLoadError:
      "This scope has no settings to show yet — they appear once the Context is available.",
    settingsUnavailable: "Settings are unavailable.",
    findSectionLabel: "Find a section",
    clearSearch: "Clear search",
    searchPlaceholder: "Search settings",
    noMatchingSectionsTitle: "No matching sections",
    noMatchingSectionsDetail: "Try another keyword.",
    sectionsAriaLabel: "Settings sections",
    invalidCatalogGroup: "Settings catalog group {kind} cannot render in surface {surface}.",
  },
} as const;
