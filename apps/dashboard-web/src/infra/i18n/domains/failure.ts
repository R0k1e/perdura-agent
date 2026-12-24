import type { ProviderErrorCodeOutput, RemoteProblemKindOutput } from "@/generated/ui/schemas";

// One sentence per RemoteProblemKind, keyed by the wire member itself so the
// catalog is total over the contract rather than parallel to it: a kind added to
// the wire fails compilation here until the Dashboard names it. Each sentence
// states the conclusion from the reader's position, never the HTTP semantics,
// and names a next step only where no control on the surface performs it.
const kind = {
  validation: "The details sent with this request were not accepted.",
  unauthenticated: "You are not signed in.",
  forbidden: "You are not allowed to do this.",
  not_found: "What this request refers to does not exist.",
  context_deleted: "This Context was deleted. Only its identity remains.",
  conflict: "This changed before the request arrived, so the request no longer applies.",
  idempotency_conflict: "This request repeats an earlier one that carried different content.",
  rate_limited: "Too many requests arrived at once. Wait a moment, then try again.",
  unavailable: "This request is unavailable right now. Try again later.",
  timeout: "The backend took too long to answer.",
  internal: "Something failed inside the backend while it handled this request.",
} as const satisfies Record<RemoteProblemKindOutput, string>;

// Why a model request failed, one sentence per provider code, for a person
// reading a failed code run or job. The provider's own words are shown beside it.
const modelRequest = {
  authentication_failed: "The model provider did not accept this model's credential. Check its API key or login in Settings.",
  timeout: "The model provider took too long to answer.",
  rate_limited: "The model provider is limiting requests, or this account is out of quota.",
  transport_failed: "The model provider could not be reached. Check the network or proxy.",
  invalid_response: "The model provider sent a reply that could not be read.",
  empty_completion: "The model provider sent an empty reply.",
  invalid_configuration: "The model provider refused the request. Check this model in Settings.",
  client_outdated: "The model provider needs a newer version of Perdura for this model.",
  unavailable: "The model provider is unavailable right now. Try again later.",
  context_overflow: "The conversation no longer fits this model's context window.",
} as const satisfies Record<ProviderErrorCodeOutput, string>;

export const failure = {
  codeRun: {
    inputValidation: "The code was given invalid input.",
    policyDenied: "Permission was denied.",
    executionFailed: "The code raised an error.",
    raised: "The code raised {type}.",
    browserCrashed: "The browser crashed, so the code could not continue.",
    sandboxFailed: "The execution environment failed.",
    resourceExhausted: "The code reached a resource limit.",
    unknown: "The failure cause was not recorded.",
  },

  unexpected: "This could not be completed. Try again. If it keeps happening, reload the page.",
  diagnosticDetails: "Technical details",
  sourceUnavailable: "A work source is unavailable.",
  sourceRecovery: "Other sources may still be available. Retry to check this source again.",
  contextUnavailable: "This space is unavailable.",
  agentClosed: "This Agent is closed, so this was not done.",
  agentClosing: "This Agent is closing, so this was not done.",
  parentAgentClosed: "The Agent this one works for is closed, so this was not done.",
  parentAgentClosing: "The Agent this one works for is closing, so this was not done.",
  closedAgentRecovery: "Send it a message to reopen it, then try again.",
  retainedSnapshot: "Showing the last loaded information. It may be out of date.",
  contextRecovery: "You can still switch workspaces. Retry to check for recovery; if this continues, restart the app or contact this connection’s administrator.",
  copyRequestId: "Copy request id",
  requestIdCopied: "Copied",

  kind,
  planeSaturation:
    "The backend is at its {budget} request limit ({limit}). Return to this tab to retry.",
  unreadableResponse: "The backend's reply could not be read. It answered with status {status}.",
  dashboardContractMismatch: "This page and the running Perdura use different versions. Restart Perdura on the device running it, then refresh this page. Update desktop or mobile apps to the same release.",
  hostUnreachable: "Perdura on {origin} is not reachable. It may be stopped or restarting.",
  hostNoResponse: "Perdura on {origin} did not respond within {seconds} s.",
  connectionKind: {
    unreachable: "No connection could be opened.",
    noResponse: "Sent, but no response arrived within {seconds} s.",
  },
  connectionRecovery: "Check that Perdura is running and this connection is reachable, then retry. For a remote connection, check Tailscale on both devices.",
  connectionDetails: "Connection details",
  httpStatus: "HTTP {status}",
  contentTypeLabel: "Content-Type:",
  allowedMethodsLabel: "Allow:",
  originLabel: "Backend said",
  modelRequest,
  modelRequestAttempts: "Tried {attempts} times.",
  providerSaidLabel: "The provider said",
  modelFailureDetail: {
    line: "{label}: {value}",
    error: "Error",
    status: "HTTP status",
    cause: "Cause",
    shape: "Rejected reply",
    elapsed: "Elapsed",
    calls: "Model calls",
    url: "Request URL",
    timeoutWait: "Timed out waiting for",
    timeoutWaitValue: {
      first_chunk: "the first streamed chunk (limit {limit})",
      next_chunk: "the next streamed chunk (limit {limit})",
    },
  },
  requestIdLabel: "Request id",
} as const;
