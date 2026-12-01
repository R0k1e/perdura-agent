// UI copy for the setup domain. Keep keys grouped by component/section; values are
// plain strings with {param} placeholders (no concatenation) — see infra/i18n/t.ts.
export const setup = {
  executionEnvironment: {
    "recheckFailed": "Recheck failed; the previous report is retained.",
    "terminal": "Run in the checkout terminal on the connected Host",
    "ready": "Verified",
    "coreUnavailable": "Core runtime needs repair",
    "browserUnavailable": "Browser needs preparation or repair",
    "sandboxUnavailable": "No system sandbox",
    "readOnly": "An operator with writable Instance settings can recheck capabilities.",
    "details": "Diagnostic details",

    "title": "Execution environment",
    "core": "Core runtime",
    "coreHelp": "What Perdura needs in order to run Agents at all.",
    "browser": "Browser (optional)",
    "browserHelp": "Lets Perdura open and read web pages; without it everything else still works.",
    "sandbox": "Process isolation",
    "sandboxHelp": "Keeps commands Perdura runs inside the workspace instead of the whole computer.",
    "checking": "Checking…",
    "recheck": "Recheck",
    "measured": "Last measured: {time}",
    "unavailable": "Unavailable",
    "unchecked": "Not checked",
    "administrator": "System preparation requires administrator privileges (sudo). Run this command in a terminal on the Host.",
    "copy": "Copy command",
    "copied": "Copied"
},
  firstRun: {
    connectLead: "Connect a model",
    useApiKey: "Use an API key", // pragma: allowlist secret
    back: "Back",
    languageLabel: "Display language",
  },
  setupDemoPage: {
    statusChecking: "Checking setup status",
    verifyingSavedDefault: "Checking your saved default model",
    statusCheckFailed: "Unable to verify setup status. Retry the connection check.",
  },
  setupEntryBlock: {
    rowLabel: "First-run setup",
    reopenButton: "Reopen",
  },
} as const;
