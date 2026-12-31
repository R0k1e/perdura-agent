function contextScopeKey(connectionId: string, contextId: string) {
  return ["contexts", connectionId, "context", contextId] as const;
}

export const queryKeys = {
  contextPlugins: (connectionId: string, contextId: string, inferenceId: string | null) => [...contextScopeKey(connectionId, contextId), "plugins", inferenceId] as const,
  contextPluginConfiguration: (connectionId: string, contextId: string, inferenceId: string | null, name: string) => [...contextScopeKey(connectionId, contextId), "plugin-configuration", inferenceId, name] as const,
  recordedMessageHistory: (connectionId: string, contextId: string | null) => ["observability", connectionId, "message-history", contextId] as const,
  contextsForConnection: (connectionId: string) => ["contexts", connectionId] as const,
  contextDirectory: (connectionId: string) => ["contexts", connectionId, "directory"] as const,
  homeDirectory: (connectionId: string) => ["contexts", connectionId, "directory", "home"] as const,
  personalContext: (connectionId: string) => ["contexts", connectionId, "personal"] as const,
  personalDelegations: (connectionId: string, requestIds: readonly string[]) => ["contexts", connectionId, "personal-delegations", requestIds] as const,
  contextAttention: (connectionId: string) => ["contexts", connectionId, "attention"] as const,
  taskPermissions: (connectionId: string) => ["contexts", connectionId, "task-permissions"] as const,
  workspaceApplications: (connectionId: string) => ["contexts", connectionId, "applications"] as const,
  contextSearch: (connectionId: string, query: string, contextId: string | null) => ["contexts", connectionId, "search", query, contextId] as const,
  contextScope: contextScopeKey,
  contextPermissions: (connectionId: string, contextId: string, inferenceId: string | null) => [...contextScopeKey(connectionId, contextId), "permissions", inferenceId] as const,
  contextActivity: (connectionId: string, contextId: string, filter: string, range: string, workItemId: string | null = null, eventId: string | null = null) => [...contextScopeKey(connectionId, contextId), "activity", filter, range, workItemId, eventId] as const,
  globalActivity: (connectionId: string | null, filter: string, range: string, limit: number, workspaceId?: string) => ["contexts", connectionId, "activity", "global", filter, range, limit, workspaceId] as const,
  // Aggregate over Contexts: no Context owns it, so a change naming any Context refreshes it.
  contextDetail: (connectionId: string, contextId: string) => [...contextScopeKey(connectionId, contextId), "detail"] as const,
  contextState: (connectionId: string, contextId: string) => [...contextScopeKey(connectionId, contextId), "state"] as const,
  contextLifecycle: (connectionId: string, contextId: string) => [...contextScopeKey(connectionId, contextId), "lifecycle"] as const,
  contextMemory: (connectionId: string, contextId: string) => [...contextScopeKey(connectionId, contextId), "memory"] as const,
  contextEvents: (connectionId: string, contextId: string) => [...contextScopeKey(connectionId, contextId), "events"] as const,
  receiptPeriod: (connectionId: string | null) => ["contexts", connectionId, "receipt-period"] as const,
  workspaceReceipts: (connectionId: string, contextId: string) => [...contextScopeKey(connectionId, contextId), "receipts"] as const,
  itemReceipt: (connectionId: string, contextId: string, workItemId: string) => [...contextScopeKey(connectionId, contextId), "receipts", workItemId] as const,
  contextProgress: (connectionId: string, contextId: string) => [...contextScopeKey(connectionId, contextId), "progress"] as const,
  contextFileRoots: (connectionId: string, contextId: string, inferenceId: string | null) => [...contextScopeKey(connectionId, contextId), "files", "roots", inferenceId] as const,
  contextFileTree: (connectionId: string, contextId: string, inferenceId: string | null, root: string, path: string) => [...contextScopeKey(connectionId, contextId), "files", "tree", inferenceId, root, path] as const,
  contextResults: (connectionId: string, contextId: string) => [...contextScopeKey(connectionId, contextId), "results"] as const,
  contextResource: (connectionId: string, contextId: string, resourceId: string) => [...contextScopeKey(connectionId, contextId), "resource", resourceId] as const,
  contextResourceText: (connectionId: string, contextId: string, resourceId: string) => [...contextScopeKey(connectionId, contextId), "resource", resourceId, "text"] as const,
  contextResult: (connectionId: string, contextId: string, submissionId: string) => [...contextScopeKey(connectionId, contextId), "result", submissionId] as const,
  contextApplications: (connectionId: string, contextId: string, inferenceId: string | null) => [...contextScopeKey(connectionId, contextId), "applications", inferenceId] as const,
  contextInferences: (connectionId: string, contextId: string) => [...contextScopeKey(connectionId, contextId), "inferences"] as const,
  contextInference: (connectionId: string, contextId: string, inferenceId: string) => [...contextScopeKey(connectionId, contextId), "inference", inferenceId] as const,
  contextCodeRuns: (connectionId: string, contextId: string) => [...contextScopeKey(connectionId, contextId), "code-runs"] as const,
  contextCodeRun: (connectionId: string, contextId: string, codeRunId: string) => [...contextScopeKey(connectionId, contextId), "code-run", codeRunId] as const,
  contextInferenceRequests: (connectionId: string, contextId: string, inferenceId: string) => [...contextScopeKey(connectionId, contextId), "inference-requests", inferenceId] as const,
  contextNamespace: (connectionId: string, contextId: string) => [...contextScopeKey(connectionId, contextId), "namespace"] as const,
  setupStatus: (connectionId: string) => ["setup", "status", connectionId] as const,
  setupConfig: (connectionId: string) => ["setup", "config", connectionId] as const,
  providerOptionsCatalog: (connectionId: string) =>
    ["provider", "options-catalog", connectionId] as const,
  providerModels: (apiRootUrl: string, provider: string, authFile?: string) =>
    ["runtime", "provider-models", apiRootUrl, provider, authFile ?? ""] as const,
  modelPrice: (apiRootUrl: string, provider: string, modelName: string) =>
    ["runtime", "model-price", apiRootUrl, provider, modelName] as const,
  backendSection: (connectionId: string, runtimeMode: string) =>
    ["backend", "section", connectionId, runtimeMode] as const,
  backendPairing: (connectionId: string) => ["backend", "pairing", connectionId] as const,
  scopedSettings: (connectionId: string) => ["settings", "scoped", connectionId] as const,
  scopedSettingsDocument: (
    connectionId: string,
    scope: string,
    contextId: string | null,
    inferenceId: string | null,
  ) => ["settings", "scoped", connectionId, scope, contextId, inferenceId] as const,
  productUpdateSummary: (connectionId: string, runtimeMode: string) =>
    ["product-update", "summary", connectionId, runtimeMode] as const,
  contextChannels: (connectionId: string, contextId: string) =>
    [...contextScopeKey(connectionId, contextId), "channels"] as const,
  channelMessages: (connectionId: string, contextId: string, channelId: string) =>
    [...contextScopeKey(connectionId, contextId), "channel-messages", channelId] as const,
  channelMessageHistory: (connectionId: string, contextId: string, channelId: string) =>
    ["channel-history", connectionId, contextId, channelId, "pages"] as const,
  channelMessageArchive: (connectionId: string, contextId: string, channelId: string) =>
    ["channel-history", connectionId, contextId, channelId, "heads"] as const,
  channelActivity: (connectionId: string, contextId: string, channelId: string) =>
    [...contextScopeKey(connectionId, contextId), "channel-activity", channelId] as const,
  channelActivityHistory: (connectionId: string, contextId: string, channelId: string) =>
    ["channel-activity-history", connectionId, contextId, channelId, "pages"] as const,
  channelActivityArchive: (connectionId: string, contextId: string, channelId: string) =>
    ["channel-activity-history", connectionId, contextId, channelId, "heads"] as const,
  channelReplyThread: (
    connectionId: string,
    contextId: string,
    channelId: string,
    anchor: string,
  ) => [...contextScopeKey(connectionId, contextId), "channel-reply-thread", channelId, anchor] as const,
  backendDirectoryLevel: (connectionId: string, path: string | null) =>
    ["filesystem", "directory-level", connectionId, path ?? "home"] as const,
  observabilityForConnection: (connectionId: string) =>
    ["observability", connectionId] as const,
  observabilityHealth: (connectionId: string) =>
    ["observability", connectionId, "runtime", "health"] as const,
  runtimeCapabilities: (connectionId: string) =>
    ["observability", connectionId, "runtime", "capabilities"] as const,
  observabilitySystemSummary: (connectionId: string) =>
    ["observability", connectionId, "runtime", "system-summary"] as const,
  observabilityAttention: (
    connectionId: string,
    jobId: string | null,
    taskId: string | null,
  ) => ["observability", connectionId, "attention", jobId, taskId] as const,
  observabilityUsage: (connectionId: string, contextId: string | null, inferenceId: string | null) =>
    ["observability", connectionId, "usage", contextId, inferenceId] as const,
  observabilityTraces: (connectionId: string, contextId: string | null, inferenceId: string | null) =>
    ["observability", connectionId, "traces", contextId, inferenceId] as const,
  observabilityTraceDetail: (connectionId: string, traceId: string) =>
    ["observability", connectionId, "traces", traceId] as const,
  observabilityContext: (connectionId: string, jobId: string) =>
    ["observability", connectionId, "job", jobId] as const,
  observabilityRun: (connectionId: string, jobId: string, taskId: string) =>
    ["observability", connectionId, "task", jobId, taskId] as const,
};

/** The connection-bearing cache namespaces refreshed by its native projection stream. */
export function queryBelongsToConnection(key: readonly unknown[], connectionId: string, apiRootUrl: string): boolean {
  if (key[0] === "runtime" && key[1] === "provider-models") return key[2] === apiRootUrl;
  if (key[0] === "observability") return key[1] === connectionId;
  if (key[0] === "contexts") return key[1] === connectionId;
  if (key[0] === "settings" && key[1] === "scoped") return key[2] === connectionId;
  if (["plugins", "setup", "provider", "backend", "product-update", "filesystem"].includes(String(key[0]))) return key[2] === connectionId;
  return false;
}

/**
 * The reads an answer to a request of this Context changes: the Context's own
 * reads, and the directory and attention that list what waits on the person.
 */
export function queryIsAnsweredBy(key: readonly unknown[], contextId: string): boolean {
  if (key[0] !== "contexts") return false;
  return (key[2] === "context" && key[3] === contextId) || key[2] === "directory" || key[2] === "attention" || key[2] === "task-permissions";
}

/** The connection's reads a Context log advance can change: Context-owned projections, never Instance administration. */
export function queryIsContextOwned(key: readonly unknown[], connectionId: string): boolean {
  if (key[0] === "contexts") return key[1] === connectionId && key[2] !== "search";
  if (key[0] === "observability") return key[1] === connectionId && key[2] !== "runtime" && key[2] !== "job";
  return key[0] === "settings" && key[1] === "scoped" && key[2] === connectionId && key[3] === "context";
}

/**
 * Whether a Context-owned read concerns a change of exactly these Contexts. A read
 * keyed by another Context is untouched; an aggregate read that lists Contexts, or
 * any key whose Context cannot be told, is refreshed, so no change goes unseen.
 */
export function queryConcernsContexts(key: readonly unknown[], connectionId: string, contextIds: ReadonlySet<string>): boolean {
  if (!queryIsContextOwned(key, connectionId)) return false;
  const owner = ((): unknown => {
    if (key[0] === "contexts") return key[2] === "context" ? key[3] : undefined;
    if (key[0] === "observability") {
      if (key[2] === "message-history") return key[3];
      if ((key[2] === "usage" || key[2] === "traces") && key.length === 5) return key[3];
      return undefined;
    }
    return key[4];
  })();
  return typeof owner !== "string" || contextIds.has(owner);
}
