// UI copy for the app domain. Keep keys grouped by component/section; values are
// plain strings with {param} placeholders (no concatenation) — see infra/i18n/t.ts.
export const app = {
  // The product's positioning line: Setup's first screen and first-use Home read it.
  headline: 'Tell it once. See what it did.',
  notificationFirstAsk: {
    label: "System notifications",
    question: "Notify you in the system when a job needs you?",
    enable: "Enable",
    decline: "No thanks",
    awaitingChoice: "Respond to the notification permission prompt.",
    siteSettings: "Allow notifications for this site in your browser’s site settings.",
    grantedMacOS: "Notifications are allowed. If none appear, also allow them in macOS System Settings → Notifications.",
    close: "Close",
  },
  apiCredential: {
    signInTitle: "Sign in",
    signInHint: "This browser is not signed in. Open a fresh sign-in link from the computer running Perdura.",
    checkSignIn: "Check sign-in",
    reconnectTitle: "Reconnect",
    reconnectHint: "This app could not connect to your Perdura session on this computer. Try connecting again.",
    reconnect: "Reconnect",
    signInInstructions: "Get a sign-in link",
    commandHint: "On the computer running Perdura, open a terminal and run:",
    commandResult: "This opens a one-time sign-in link in the browser on that computer.",
    connecting: "Connecting securely…",
    reconnecting: "Reconnecting…",
    pairingWait: "Check that the computer shows the same code, then allow it there.",
    pairingExpired: "This code has expired. Scan a new QR code on your computer.",
    pairingDenied: "This device is not signed in. Scan a fresh sign-in QR code from the computer running Perdura, then approve the matching code there.",
  },
  remoteBackendGuide: {
    urlPlaceholder: "https://device.tailnet.ts.net",
    progressLabel: "Tailscale connection prerequisites",
    chooseDeviceTitle: "Choose the device you want to connect",
    chooseDeviceDetail:
      "Perdura will show the correct official Tailscale installation path before the private Dashboard address.",
    installKicker: "Step 2 · {device}",
    installTitle: "Install Tailscale first",
    installDetail:
      "The Perdura address cannot open until Tailscale is installed and connected on this device.",
    downloadTailscale: "Download Tailscale",
    changeDevice: "Choose a different device",
    installedConfirmation: "I installed Tailscale",
    signInTitle: "Sign in to the same tailnet",
    signInDetail:
      "Open Tailscale, sign in with the account that can access the Perdura host, and turn the connection on.",
    signInAppGuidance:
      "Open the Tailscale app you just installed — it prompts you to sign in automatically.",
    signInCliGuidance: "Open a terminal and run:",
    signInCliCommand: "tailscale up",
    signInConfirmation: "I signed in to the same tailnet",
    verifyDeviceTitle: "Confirm the Perdura host is online",
    verifyDeviceDetail:
      "In the Tailscale device list, confirm that the Perdura backend is visible and online.",
    deviceVisibleConfirmation: "I can see this device online",
    startOver: "Restart Tailscale setup",
    copyQrValue: "Copy {label} value",
    qrAlt: "{label} QR code",
    valueCopied: "Value copied",
    scanOrCopy: "Scan to continue · click to copy",
    qrGenerationFailed:
      "The QR image could not be generated. Use the download or copy action instead.",
  },
  desktopRuntimeGate: {
    failureTitle: "Local runtime did not become ready.",
    failureBody:
      "The desktop app is running, but its Perdura Runtime has not reported a healthy local API yet.",
    runtimeOutputTitle: "Runtime output",
    exitedTitle: "The local Perdura Runtime stopped.",
    exitedBody:
      "The Runtime this app started has exited. Its last output is below; it usually names the cause, such as another Perdura Runtime holding the instance or another process using the port.",
    exitedReopen: "Fix the cause, then quit and reopen Perdura Dashboard.",
    exitCode: "Exit code {code}",
    exitSignal: "Stopped by signal {signal}",
    exitUnknown: "Exit status unknown",
    translocatedTitle: "Move the app and allow opening.",
    translocatedBody:
      "macOS is running this copy from a temporary read-only location because it still carries the download quarantine attribute. Move Perdura Dashboard to /Applications, then allow opening.",
    translocatedReopen: "Perdura Dashboard will reopen from Applications.",
    allowOpeningButton: "Allow opening",
    notInApplications: "Perdura Dashboard is not in Applications yet. Move it there, then allow opening.",
    allowOpeningFailed:
      "The download warning could not be cleared. Try again, or open Perdura Dashboard from Applications yourself.",
    versionMismatchTitle: "Another Perdura version is already running.",
    versionMismatchBody:
      "Quit the other Perdura Runtime before opening this app. This window will not start a second Runtime.",
    retryButton: "Retry startup check",
    remoteUrlLabel: "Or connect to a Tailscale Serve backend",
    connectRemote: "Connect remote backend",
    validatingRemote: "Validating…",
    startingTitle: "Starting local Perdura runtime",
    startingBody:
      "Waiting for the app's Perdura Runtime to expose the local API before the dashboard opens.",
    modeKicker: "desktop-app",
  },
  runtimeHealthGate: {
    diagnosticsUnavailable: "Runtime health diagnostics are unavailable.",
  },
  clientConnectionGate: {
    connectionRequiredTitle: "Connect to Perdura",
    connectionRequiredBody:
      "Connect this device to the backend's Tailscale network before adding Perdura.",
    splitTunnelNote:
      "If Tailscale split tunneling is enabled, make sure Perdura is not excluded from the tunnel.",
    urlLabel: "Tailscale Serve URL",
    connectButton: "Connect",
    checkingButton: "Checking…",
    remoteNotReadyTitle: "Remote service is not ready.",
    remoteNotReadyBody: "The configured remote endpoint did not pass the startup readiness check.",
    retryHealthCheckButton: "Retry health check",
    replaceConnectionButton: "Replace backend",
    confirmConnection: "Add and validate the Perdura backend at {origin}?",
    checkingTitle: "Checking remote Perdura service",
    checkingBody: "The mobile shell waits for a reachable remote API before it renders the main app.",
    modeKicker: "mobile-app",
  },
  productUpdate: {
    availableStatus: "Perdura {version} is available.",
    currentStatus: "Perdura {version} is up to date.",
    unpublishedStatus: "No published release yet.",
    unknownStatus: "Could not check for updates. Try again later.",
    noReleaseVersion: "none",
    diagnosticDetails: "Diagnostic details",
    unknownVersion: "unknown",
    guidedNotice:
      "Perdura {version} is available. Open Settings → General → Update for upgrade instructions.",
  },
  router: {
    pendingLabel: "Loading route",
    notFound: "Route not found.",
  },
  dashboardFrame: {
    contextOwnerRequired: "This application requires a Context owner.",
    unavailableTitle: "Dashboard unavailable",
    unavailableDefaultReason: "Its assets couldn’t be loaded.",
  },
} as const;
