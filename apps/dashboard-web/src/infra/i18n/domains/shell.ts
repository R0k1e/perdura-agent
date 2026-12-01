// UI copy for the shell domain. Keep keys grouped by component/section; values are
// plain strings with {param} placeholders (no concatenation) — see infra/i18n/t.ts.
export const shell = {
  panelColumn: {
    valuesEmpty: "This Run has no Variable yet.",
    functionsEmpty: "This Run has no Function yet.",
  },
  noticeOverlay: {
    dismissNotice: "Dismiss notice",
  },
  liveConnection: {
    reconnecting: "Lost the live connection to Perdura. Reconnecting; this page updates as soon as it is back.",
    stopped: "The live connection to Perdura stopped. {reason} Until it reconnects, this page does not update.",
    reconnect: "Reconnect",
    stoppedShort: "Live connection stopped",
  },
  sandboxNotice: {
    enableWithSudo: "Jobs here run without the sandbox. To turn it on, run this in the Perdura folder (it asks for sudo), then restart Perdura:",
    enable: "Jobs here run without the sandbox. To turn it on, run this in the Perdura folder, then restart Perdura:",
    fullAccess: "full-access runs with no OS sandbox.",
    degraded: "no system sandbox",
    noSystemSandbox: "no system sandbox",
    copy: "Copy",
    copied: "Copied",
  },
  overlayStack: {
    setupAriaLabel: "Setup overlay",
    closeSetup: "Close setup",
  },
  productUpdateDialog: {
    title: "Product update",
    currentLabel: "Current",
    latestLabel: "Latest",
    backendLabel: "Backend",
    openUpgradeLink: "Open the upgrade page",
    primaryCommandLabel: "Primary command",
  },
  sidebarNav: {
    localConnection: "Local",
    personalSpace: "Personal space",
    connectionUnknown: "Unknown",
    brandName: "Perdura",
    "instanceStatusConnected": "Connected",
    "limitsLabel": "Limits",
    "connectionSettings": "{connection} · {status}. Open Settings",
    "limitsRefreshFailed": "Refresh failed; showing previous limits.",
    "limitsLoading": "Loading limits…",
    "limitsUnsupported": "Limits unavailable for this provider.",
    "limitsNeedSetup": "Set up model access to view limits.",
    "limitsUnavailable": "Limits unavailable. Try refreshing.",
    "limitsRemaining": "{percent}% left",
    "limitsMeter": "Default model {window} remaining",
    instanceStatusNotRunning: "Not responding",
  },
} as const;
