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
  contextSummary: (connectionId: string, contextId: string) => [...contextScopeKey(connectionId, contextId), "summary"] as const,
  contextProgress: (connectionId: string, contextId: string) => [...contextScopeKey(connectionId, contextId), "progress"] as const,
  contextFiles: (connectionId: string, contextId: string) => [...contextScopeKey(connectionId, contextId), "files"] as const,
  contextFileRoots: (connectionId: string, contextId: string, inferenceId: string | null) => [...contextScopeKey(connectionId, contextId), "files", "roots", inferenceId] as const,
  contextFileTree: (connectionId: string, contextId: string, inferenceId: string | null, root: string, path: string) => [...contextScopeKey(connectionId, contextId), "files", "tree", inferenceId, root, path] as const,
  contextFileContent: (connectionId: string, contextId: string, inferenceId: string | null, root: string, path: string) => [...contextScopeKey(connectionId, contextId), "files", "content", inferenceId, root, path] as const,
  contextResults: (connectionId: string, contextId: string) => [...contextScopeKey(connectionId, contextId), "results"] as const,
  workspaceResults: (connectionId: string, contextId: string) => [...contextScopeKey(connectionId, contextId), "workspace-results"] as const,
  contextResource: (connectionId: string, contextId: string, resourceId: string) => [...contextScopeKey(connectionId, contextId), "resource", resourceId] as const,
  contextResourceText: (connectionId: string, contextId: string, resourceId: string) => [...contextScopeKey(connectionId, contextId), "resource", resourceId, "text"] as const,
  contextResult: (connectionId: string, contextId: string, submissionId: string) => [...contextScopeKey(connectionId, contextId), "result", submissionId] as const,
  contextHistory: (connectionId: string, contextId: string) => [...contextScopeKey(connectionId, contextId), "history"] as const,
  contextApplications: (connectionId: string, contextId: string, inferenceId: string | null) => [...contextScopeKey(connectionId, contextId), "applications", inferenceId] as const,
  contextConversation: (connectionId: string, contextId: string, channelId: string | null) => [...contextScopeKey(connectionId, contextId), "conversation", channelId] as const,
  contextInferences: (connectionId: string, contextId: string) => [...contextScopeKey(connectionId, contextId), "inferences"] as const,
  contextInference: (connectionId: string, contextId: string, inferenceId: string) => [...contextScopeKey(connectionId, contextId), "inference", inferenceId] as const,
  contextCodeRuns: (connectionId: string, contextId: string) => [...contextScopeKey(connectionId, contextId), "code-runs"] as const,
  contextCodeRun: (connectionId: string, contextId: string, codeRunId: string) => [...contextScopeKey(connectionId, contextId), "code-run", codeRunId] as const,
  contextInferenceRequests: (connectionId: string, contextId: string, inferenceId: string) => [...contextScopeKey(connectionId, contextId), "inference-requests", inferenceId] as const,
  contextNamespace: (connectionId: string, contextId: string) => [...contextScopeKey(connectionId, contextId), "namespace"] as const,
  jobsRoot: ["jobs"] as const,
  tasksRoot: ["tasks"] as const,
  productUpdateRoot: ["product-update"] as const,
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
  scopedSettingsDocument: (
    connectionId: string,
    scope: string,
    contextId: string | null,
    inferenceId: string | null,
  ) => ["settings", "scoped", connectionId, scope, contextId, inferenceId] as const,
  productUpdateSummary: (connectionId: string, runtimeMode: string) =>
    ["product-update", "summary", connectionId, runtimeMode] as const,
  pluginsRoot: ["plugins"] as const,
  pluginsHub: ["plugins", "hub"] as const,
  // The agent-visible Tool catalog forest, read from the Plugin Registry. Not
  // job-scoped (it is registration state, not a Job's own grant), so it is
  // keyed by connection alone -- the same axis a reconnect invalidates.
  toolDirectory: (connectionId: string) => ["plugins", "tool-directory", connectionId] as const,
  scopedPluginsHub: (connectionId: string, jobId: string, taskId: string | null) =>
    ["plugins", "hub", connectionId, jobId, taskId] as const,
  pluginStatusEntry: (
    connectionId: string,
    name: string,
    jobId: string | null,
    taskId: string | null,
  ) => ["plugins", "status-entry", connectionId, name, jobId, taskId] as const,
  pluginConfig: (connectionId: string, name: string) =>
    ["plugins", "config", connectionId, name] as const,
  jobOwnerPluginConfig: (connectionId: string, jobId: string, name: string) =>
    ["plugins", "job-owner-config", connectionId, jobId, name] as const,
  taskOwnerPluginConfig: (
    connectionId: string,
    jobId: string,
    taskId: string,
    name: string,
  ) => ["plugins", "task-owner-config", connectionId, jobId, taskId, name] as const,
  jobsList: ["jobs", "list"] as const,
  // Per-connection job list. Prefixed by jobsList so invalidating jobsList refreshes every
  // connection's list at once (react-query matches by key prefix).
  jobsListForConnection: (connectionId: string) =>
    ["jobs", "list", connectionId] as const,
  jobLedger: (connectionId: string, jobId: string) =>
    ["jobs", "ledger", connectionId, jobId] as const,
  // Prefix of every jobLedger key on one connection, so a reconnecting
  // projection stream can reconcile every loaded ledger in one invalidation
  // without tracking which jobs are loaded.
  jobLedgersForConnection: (connectionId: string) =>
    ["jobs", "ledger", connectionId] as const,
  // What each Task of one Job held at that Task's newest recorded CodeRun. Its own
  // key rather than a field on the ledger: these figures change when a CodeRun
  // settles and on no other event, which is precisely the event the ledger is
  // not invalidated by.
  jobTaskNamespaces: (connectionId: string, jobId: string) =>
    ["jobs", "task-namespaces", connectionId, jobId] as const,
  // The same two-level prefix convention the ledger follows, so a reconnecting
  // projection stream reconciles every loaded one in a single invalidation.
  jobTaskNamespacesForConnection: (connectionId: string) =>
    ["jobs", "task-namespaces", connectionId] as const,
  taskChannel: (connectionId: string, jobId: string, taskId: string) =>
    ["tasks", "channel", connectionId, jobId, taskId] as const,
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
  taskReplyThread: (
    connectionId: string,
    jobId: string,
    taskId: string,
    anchor: string,
  ) => ["tasks", "reply-thread", connectionId, jobId, taskId, anchor] as const,
  taskProcess: (connectionId: string, jobId: string, taskId: string) =>
    ["tasks", "process", connectionId, jobId, taskId] as const,
  taskTimeline: (connectionId: string, jobId: string, taskId: string) =>
    ["tasks", "timeline", connectionId, jobId, taskId] as const,
  // Day-bounded: keyed by the exact window so paging to another day is a
  // fresh cache entry, not a stale one.
  jobTimeline: (
    connectionId: string,
    jobId: string,
    dayStart: number,
    dayEnd: number,
  ) => ["jobs", "timeline", connectionId, jobId, dayStart, dayEnd] as const,
  // Prefix of every jobTimeline key for one job, regardless of day window, so
  // an SSE event naming only a job_id can invalidate every loaded day page in
  // one call.
  // Not a second cache identity: nothing is ever fetched under this key.
  jobTimelineForJob: (connectionId: string, jobId: string) =>
    ["jobs", "timeline", connectionId, jobId] as const,
  // The same two-level prefix convention jobLedgersForConnection and
  // jobTaskNamespacesForConnection already establish, so a reconnecting
  // projection stream reconciles every loaded Job-scope Timeline entry, for
  // every job, in a single invalidation.
  jobTimelineForConnection: (connectionId: string) =>
    ["jobs", "timeline", connectionId] as const,
  taskPromptShapes: (connectionId: string, jobId: string, taskId: string) =>
    ["tasks", "prompt-shapes", connectionId, jobId, taskId] as const,
  jobTasks: (connectionId: string, jobId: string) =>
    ["tasks", "list", connectionId, jobId] as const,
  // Every event list of one job, job-scoped and per-task alike. Prefixed by this so
  // invalidating it refreshes whichever one is open (react-query matches by key prefix).
  jobEventLists: (connectionId: string, jobId: string) =>
    ["tasks", "events", connectionId, jobId] as const,
  taskEvents: (connectionId: string, jobId: string, taskId: string) =>
    ["tasks", "events", connectionId, jobId, taskId] as const,
  // Activity is read once per Job and narrowed by the Task filter, so that filter value is
  // part of the cache identity: two Task scopes of the same Job are two different reads.
  jobEventActivity: (connectionId: string, jobId: string, taskId: string | null) =>
    ["jobs", "event-activity", connectionId, jobId, taskId] as const,
  jobFilesTreeLevel: (
    connectionId: string,
    jobId: string,
    root: string,
    dirPath: string,
  ) => ["jobs", "files-tree-level", connectionId, jobId, root, dirPath] as const,
  jobFile: (connectionId: string, jobId: string, root: string, path: string) =>
    ["jobs", "file", connectionId, jobId, root, path] as const,
  namedMounts: (connectionId: string, jobId: string) =>
    ["jobs", "named-mounts", connectionId, jobId] as const,
  // The Job's one memory store, read live at Job scope rather than from a
  // Task's own recorded CodeRun context.
  jobMemory: (connectionId: string, jobId: string) =>
    ["jobs", "memory", connectionId, jobId] as const,
  // The instance store every Job reads, read live at instance scope.
  instanceMemory: (connectionId: string) => ["instance", "memory", connectionId] as const,
  instanceMemoryConcept: (connectionId: string, path: string) =>
    ["instance", "memory-concept", connectionId, path] as const,
  backendDirectoryLevel: (connectionId: string, path: string | null) =>
    ["filesystem", "directory-level", connectionId, path ?? "home"] as const,
  taskFilesTreeLevel: (
    connectionId: string,
    jobId: string,
    taskId: string,
    root: string,
    dirPath: string,
  ) => ["tasks", "files-tree-level", connectionId, jobId, taskId, root, dirPath] as const,
  taskFile: (
    connectionId: string,
    jobId: string,
    taskId: string,
    root: string,
    path: string,
  ) => ["tasks", "file", connectionId, jobId, taskId, root, path] as const,
  taskCodeRunDetail: (connectionId: string, jobId: string, taskId: string, codeRunNumber: number) =>
    ["tasks", "code-run-detail", connectionId, jobId, taskId, codeRunNumber] as const,
  // Every single-CodeRun read of one Task, as one prefix. A CodeRun settling changes
  // that CodeRun's own view and names no index the invalidator could address, so
  // the fact has to be spendable against the whole Task's CodeRuns at once.
  taskCodeRunScope: (connectionId: string, jobId: string, taskId: string) =>
    ["tasks", "code_run", connectionId, jobId, taskId] as const,
  // The single-CodeRun read, addressed by `number` for the same reason
  // `taskCodeRunDetail` is: a caller that only has a CodeRun id (a citation the
  // paginated Timeline has not loaded) resolves it through `taskCodeRuns` first.
  taskCodeRun: (connectionId: string, jobId: string, taskId: string, codeRunNumber: number) =>
    ["tasks", "code_run", connectionId, jobId, taskId, codeRunNumber] as const,
  // The complete, unpaginated CodeRun list for one Task — the one read addressed
  // by CodeRun id rather than index, so a caller holding only a citation's id can
  // resolve it without paging the windowed Timeline forward.
  taskCodeRuns: (connectionId: string, jobId: string, taskId: string) =>
    ["tasks", "code_runs", connectionId, jobId, taskId] as const,
  // The read is addressed by `number`, so the entry it caches is too. A CodeRun id
  // identifies the same CodeRun but addresses nothing, and keying on it would give one
  // CodeRun two entries the moment a caller can name a CodeRun the Timeline has not loaded.
  taskCodeRunFullContext: (
    connectionId: string,
    jobId: string,
    taskId: string,
    codeRunNumber: number,
  ) =>
    [
      "tasks",
      "code-run-full-context",
      connectionId,
      jobId,
      taskId,
      codeRunNumber,
    ] as const,
  dashboardsRoot: ["dashboards"] as const,
  dashboardsForConnection: (connectionId: string) =>
    ["dashboards", connectionId] as const,
  dashboardsForJob: (connectionId: string, jobId: string) =>
    ["dashboards", connectionId, jobId] as const,
  dashboards: (
    connectionId: string,
    jobId: string | null,
    taskId: string | null,
  ) => ["dashboards", connectionId, jobId, taskId] as const,
  // Diagnostics reads. Every one is prefixed by the connection so a reconnect
  // reconciles the whole surface in one invalidation, and the scoped reads sit
  // under a per-kind prefix so a change under one Task can invalidate every
  // scope that could have grouped it without enumerating them.
  observabilityRoot: ["observability"] as const,
  observabilityForConnection: (connectionId: string) =>
    ["observability", connectionId] as const,
  // Process gauges and the stored health report: sampled values with no change
  // event of their own, re-read on reconnect and on an explicit refresh.
  observabilityRuntime: (connectionId: string) =>
    ["observability", connectionId, "runtime"] as const,
  observabilityHealth: (connectionId: string) =>
    ["observability", connectionId, "runtime", "health"] as const,
  runtimeCapabilities: (connectionId: string) =>
    ["observability", connectionId, "runtime", "capabilities"] as const,
  observabilitySystemSummary: (connectionId: string) =>
    ["observability", connectionId, "runtime", "system-summary"] as const,
  observabilityAttentionForConnection: (connectionId: string) =>
    ["observability", connectionId, "attention"] as const,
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
  observabilityRunsForJob: (connectionId: string, jobId: string) =>
    ["observability", connectionId, "task", jobId] as const,
  observabilityRun: (connectionId: string, jobId: string, taskId: string) =>
    ["observability", connectionId, "task", jobId, taskId] as const,
  observabilityCodeRunTranscript: (
    connectionId: string,
    jobId: string,
    taskId: string,
    codeRunNumber: number,
  ) =>
    [
      "observability",
      connectionId,
      "task",
      jobId,
      taskId,
      "transcript",
      codeRunNumber,
    ] as const,
  // The one recorded Message a Job's `pending_request_task_id` names, read for
  // the opening surface's plain-language "wants" line. Its own key rather than
  // `taskChannel`: that key is owned by an infinite, paginated query shape, and
  // this is a single bounded read of the interaction-request kind only — two
  // different query shapes must not share one cache entry.
  glanceOpeningPendingRequest: (
    connectionId: string,
    jobId: string,
    taskId: string,
    messageId: string,
  ) => ["glance", "opening-pending-request", connectionId, jobId, taskId, messageId] as const,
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
