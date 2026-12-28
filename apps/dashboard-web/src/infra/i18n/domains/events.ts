// UI copy for the events domain. Keep keys grouped by component/section; values are
// plain strings with {param} placeholders (no concatenation) — see infra/i18n/t.ts.
export const events = {
  triggers: {unreadable: "Damaged trigger", unreadableBody: "Its stored record cannot be read ({record}). It does not run and cannot be resumed. Remove it, then ask Perdura to set it up again.", remove: "Remove", removePrompt: "Remove this damaged trigger?", removeConsequence: "It will be deleted. The records of its earlier runs are kept.", createdByAgent: "To add a rule, tell Perdura, for example “remind me every day at 8.”", details: "Details", emptyTitle: "No automatic runs yet", emptyBody: "Tell Perdura in the conversation, for example “remind me every day at 8”, and the rule appears here."},
  row: {
    cancelConfirmPrompt: "Stop this trigger?",
    confirmCancel: "Stop trigger",
    viewRecords: "View execution records",
    stopTrigger: "Stop this trigger",
    resume: "Resume",
  },
  cancel: {
    confirmConsequence: "This trigger will not fire again and cannot be restored. Its existing records are kept.",
  },
  commands: {
    counts: "Ran {attempts} · skipped {skipped}",
    latest: "Latest command at {at}",
    exit: "Latest command at {at} · exit code {code}",
  },
  fireTimeline: {
    empty: "No individual fire records stored yet.",
    outcomeSucceeded: "Succeeded",
    outcomeFailed: "Failed",
    outcomeRejected: "Skipped",
    outcomeUnsettled: "Outcome unsettled",
    outcomeUnreadable: "Unreadable",
    unreadable: "This record is damaged: {record}",
    agentWoken: "Woke the Agent with the event",
    codeSettled: "Function completed",
    codeFailed: "Function failed: {error}",
    codeRunning: "Function running",
    // What arrived, in one line and without rendering any of it. The webhook
    // line deliberately states the body's size instead of its content: the
    // content is external input and is read one click away, by a reader who
    // asked for it.
    webhookSummary: "Delivery to {endpoint} · {eventName} · {headers} headers · {characters} characters",
    fileSummary: "{change} · {path}",
    timerSummary: "Schedule {schedule} · fire {ordinal}",
  },
  payload: {
    defaultTitle: "Payload",
    truncated: "… {omitted} more characters recorded and not shown",
    unavailable: "This record could not be shown as text.",
  },
  // What varies per event: the specifics of its own source, phrased for a
  // reader. The former copy described what a rule kind does in general and was
  // identical on every row sharing a source and action.
  // One interval in whole hours, minutes or seconds.
  interval: {
    hours: { one: "{count} hour", other: "{count} hours" },
    minutes: { one: "{count} minute", other: "{count} minutes" },
    seconds: { one: "{count} second", other: "{count} seconds" },
  },
  source: {
    workItemEnds: "When work item {id} ends",
    every: "Every {interval}",
    cronNext: "Scheduled by cron · next {at}",
    cronScheduled: "Scheduled by cron",
    after: "Once, {delay} after registration",
    at: "Once, at {at}",
    unscheduled: "No schedule set",
    fileHeadline: "{paths} — {changes}",
    morePaths: "+{count} more",
    fireAtLabel: "Fires at",
    cronLabel: "Cron expression",
    timezoneLabel: "Time zone",
    intervalLabel: "Interval",
    fireLimitLabel: "Fire limit",
    delayLabel: "Delay after arming",
    pathsLabel: "Watched paths",
    changesLabel: "Change kinds",
    subdirectoriesLabel: "Subdirectories",
    subdirectoriesIncluded: "Included",
    subdirectoriesExcluded: "Excluded",
    conditionLabel: "Only when",
    messageHeadline: "When a matching message arrives",
    channelLabel: "Channel",
    senderLabel: "Sender",
    replyToLabel: "Replying to",
  },
  action: {
    wakeHeadline: "Wakes the Agent with the event",
    unreadable: "The stored function is damaged: {record}",
    functionLabel: "Function",
    notifyLabel: "Notify the Agent",
  },
  // `CodeRunNotify`: which settlements of a function run wake the Agent.
  notify: {
    always: "After every run",
    on_failure: "When a run fails",
    never: "Never",
  },
  sourceKind: {
    timer: "Timer",
    webhook: "Webhook",
    file: "File",
    workItem: "Work item",
    message: "Message",
  },
  // `EventSubscriptionStatus`'s own public lifecycle, read by the events
  // browser panel's detail head (`EventsBrowserPanel.tsx`) — distinct from
  // `group` below, which buckets a subscription by whether it has fired yet.
  subscriptionStatus: {
    active: "Enabled",
    paused: "Paused",
    exhausted: "Firing limit reached",
    oneShotFired: "Fired",
    cancelled: "Stopped",
  },
  pauseReason: {
    consecutive_failures: "Paused after several failed runs in a row",
    outcome_unknown: "Paused because it is unknown how its last run ended",
    record_unreadable: "Paused because a stored record it needs is damaged",
    withError: "{reason}: {error}",
  },
  recentRuns: {
    title: "Recent runs",
    empty: "No runs yet.",
  },
  overview: {
    nextFireAt: "Next {at}",
  },
  detail: {
    schedule: "Schedule",
    action: "What runs",
    execution: "Execution records",
    inZone: "Time zone {name}",
    nextFire: "Next fire",
    sourceRecord: "Advanced information",
    fullAction: "Show full content",
    collapseAction: "Show less",
    eventId: "Event id",
    registeredAt: "Registered",
    sourceRuntime: "Source runtime",
    rawInterval: "Interval (seconds)",
    rawDelay: "Delay (seconds)",
  },
} as const;
