// UI copy for the workbench domain. Keep keys grouped by component/section; values are
// plain strings with {param} placeholders (no concatenation) — see infra/i18n/t.ts.
export const workbench = {
  stepDialog: {
    runLabel: "Run: {name}", previous: "Previous step",
    next: "Next step",
    position: "{current} / {total}",
    tabsLabel: "Step parts",
    outputHeading: "Output",
    variablesHeading: "Variables",
    codeHeading: "Code",
    noOutput: "No printed output.",
    noCode: "This step ran no code.",
    codeNotYet: "The model is still writing this step's code.",
    noChanges: "This step changed nothing.",
    changesNotYet: "Changes appear when this step finishes.",
    changesNotRecorded: "This step's changes were not recorded.",
    changesRest: "{count} more",
    changesOmitted: "{count} more were not recorded",
    openChange: "Open",
    collapse: "Collapse",
    expand: "Expand",
    runDetails: "Run details",
    wakeTemplate: "Woken by {reason}",
    wakeTaskStart: "the task starting",
    wakePreviousStep: "the previous step's result",
    wakeYourMessage: "your message",
    wakeExternalMessage: "an outside message",
    wakeOtherWork: "other work",
    wakeEvent: "an event",
    wakeSystem: "the system",
    thinking: "Thinking {duration}",
    execution: "Running {duration}",
    searchPlaceholder: "Search steps or type a number",
    searchClear: "Clear search",
    filterAll: "All",
    filterFailed: "Failed",
    filterWaiting: "Waiting",
    noMatch: "No matching steps.",
    loadingSteps: "Loading more steps",
    stepsLoadFailed: "More steps could not be loaded.",
    failureLocationLabel: "Failed at",
    metaStart: "Start",
    metaDuration: "Duration",
    metaModel: "Model",
    metaTokens: "Tokens",
    tokensInOut: "{input} in · {output} out",
    tokensInOutCached: "{input} in ({cached} cached) · {output} out",
    toolCallsLocate: "select one to find its line",
    stateVariables: "Variables",
    stateHandles: "Handles",
    stateFunctions: "Functions",
    markNew: "new",
    markChanged: "changed",
    markRemoved: "removed",
    returnNotTaken: "The return on line {line} did not end the task. The Agent reads this step's result and continues in the next step.",
    returnNotTakenAnyLine: "This step's return did not end the task. The Agent reads this step's result and continues in the next step.",
    interruptedBeforeCode: "Perdura stopped before this step's code ran. Nothing ran, and the work continued in the next step.",
    recordedTimeLabel: "Recorded",
    fullContextTokens: "{tokens} tokens",
    fullContextTokensCached: "{tokens} tokens, {cached} cached",
    rawTextLabel: "Raw text",
    runtimeNoteLabel: "Runtime note",
  },
  stepDetailInspector: {
    stepLabel: "Step",
    retainedTurnsLabel: "retained turns",
    mailboxCharactersLabel: "Mailbox chars",
    mailboxMessagesLabel: "Mailbox Messages",
    memoryHitsLabel: "memory hits",
    stepIdentityLabel: "Technical identifiers",
    operationLabel: "Operation",
    modelLabel: "Model",
    parserLabel: "Code format",
    charactersUnit: "chars",
    mediaBlockCountTemplate: "+{count} media",
    mediaBlockLabel: "media_ref · {mediaType} · {path}",
    callLabel: "{name} · {callId}",
    charactersOmittedTemplate: "{count} omitted",
    loadingLabel: "loading",
    errorLabel: "error",
    unavailableLabel: "unavailable",
    noDataLabel: "no data",
    mailboxHeading: "Messages received",
    loadingMailbox: "Loading mailbox",
    mailboxLoadFailed: "Mailbox could not be loaded.",
    mailboxEmpty: "The recorded Mailbox is empty.",
    mailboxUnavailable: "Mailbox is unavailable: {reason}.",
    structuredMailboxUnavailable: "Structured Mailbox is unavailable for this recorded Step.",
    // The standing prose this Step's own assembly carried — Job, Language,
    // Task, Skills, Instructions and any declared contribution. Kept
    // under the name the Data Plane's own fold used, because it is the same
    // content read at one chosen Step instead of at the newest one.
    assemblyHeading: "Standing text",
    capabilitiesHeading: "Capabilities",
    assemblyMetaTemplate: "{sections} sections · {characters} chars",
    loadingAssembly: "Loading assembled text",
    assemblyLoadFailed: "Assembled text could not be loaded.",
    assemblyUnavailable: "Assembled text is unavailable: {reason}.",
    assemblyEmpty: "The recorded assembly carried no standing text.",
    // The recording is absent, which is not the same as an assembly that
    // carried nothing — and the verbatim Provider prompt is never flattened
    // back into these sections to stand in for it.
    structuredAssemblyUnavailable:
      "Structured assembled text is unavailable for this recorded Step.",
    // The four parts an AgentVisibleMessage carries, under the names the Agent
    // itself reads them by, in that reading order. `meta` is one of
    // them and is always carried: a Message always has its own id.
    messageMetaHeading: "meta",
    messageDataHeading: "data",
    messageGuideHeading: "guide",
    messageMemoryHeading: "memory",
    // How many of the four this Message carries, stated before it is opened.
    messagePartsCountTemplate: "{count} parts",
    copyProgramOutput: "Copy program output",
    stepExecutionInProgress: "This step is still running.",
    fullContextHeading: "Full context sent to the model",
    loadingFullContext: "Loading full context",
    fullContextLoadFailed: "Full Context could not be loaded.",
    fullContextUnavailable: "Full Context is unavailable: {reason}.",
    fullContextEmpty: "The recorded Full Context is empty.",
    // One clause per member of `DashboardStepContextUnavailableReason`. None of the
    // three is retention: a Step that recorded a snapshot stays readable however old.
    snapshotNotRecordedReason: "agent prompt snapshot was not recorded",
    decisionNotRequestedReason: "decision was not requested",
    noStepRecordedReason: "no Step has been recorded",
    unknownUnavailableReason: "unknown reason",
    attemptBadgeTemplate: "attempt {attempt}",
    toolWorkAttributionTemplate: "In work: {description}",
    mailboxItemCount: "{count} messages",
    functionDefinedAtStepTemplate: "Defined at Step {step}",
    functionCreatedAtStepTemplate: "Created at Step {step}",
    functionLastModifiedAtStepTemplate: "Last modified at Step {step}",
    toolCallsSubheading: "Tool calls",
    recordedFileTouchesHeading: "Files read and written",
    recordedFileTouchesCountTemplate: "{count} paths",
    recordedFileTouchesHelpTemplate:
      "Resolved as of {time}. Only recorded syscall touches are listed; ordinary Python file I/O and shell commands are not included.",
    recordedFileTouchesEmpty: "No file touch was recorded for this Step.",
    recordedFileTouchRead: "read",
    recordedFileTouchWrite: "write",
    recordedFileTouchUnknown: "direction not recorded",
    recordedFileTouchNoCurrentRoot: "no current root",
    recordedFileTouchOwnerTemplate: "{owner} · {root}",
    recordedFileTouchesTruncatedTemplate: "Showing {shown} of {total} recorded paths.",
    // The observation section: what this Step's recorded snapshot held —
    // Functions, Variables and Handles — the same sections "what does this
    // Task hold now" renders, at this one Step instead of the newest.
    // Collapsed by default; the count states its size before it is opened.
    // Renamed from "Observation": this heading is the sole surface for the
    // live namespace since the raw-text "Namespace" leaf in the 组装文本 tree
    // was removed (StepAssembledSections.tsx) -- one concept, one name, kept
    // untranslated the same way "Job"/"Task" are (see the zh-CN locale).
    observationHeading: "State held",
    observationCountTemplate: "{functions} function · {variables} values · {handles} Handle",
    // The state segment's own form (PROMPT-TAIL-011, APPEND-011), read from
    // the recorded snapshot's form/full_reason, never parsed from the
    // `[State @ Step N]` / `[State Changes @ Step N]` heading text. A changes
    // form is always relative to the Step immediately before it, so it names
    // no base Step of its own.
    stateFormFullTemplate: "Full state — {reason}",
    stateFormChangesLabel: "Changes since the previous Step",
    // One clause per `FullStateReason` member, in Step admission's own
    // vocabulary: why this Step's state segment is a full statement rather
    // than a changes form.
    stateFormFullReasonNoAnchorLabel: "no retained anchor",
    stateFormFullReasonInterruptedNamespaceLabel:
      "interrupted Step did not save its names",
    stateFormFullReasonAgentRefreshLabel: "the Agent requested a refresh",
    stateFormFullReasonChangesNotShorterLabel: "changes would not be shorter",
    stateFormFullReasonUnknownLabel: "reason not recorded",
    compositionHeading: "Prompt composition",
    // Inference and execution are separately measured, so a Step that recorded
    // only one of them states only that one. Their sum is not offered: it would
    // be a duration nobody took.
    // Two quantities with two denominators: the prompt the Provider billed in
    // tokens, and the characters the record actually carries.
    charactersRatioTemplate: "{prompt} / {output} chars",
    toolUseCountTemplate: "{count} calls",
    // The parts of one call. They read as one set, so none of them is
    // translated and none is capitalised.
    toolCallArgsLabel: "args",
    toolCallResultLabel: "result",
    // A syscall that had not settled when the Step ended. "No answer yet" and
    // "answered with nothing" are different facts, so the pending state is
    // stated rather than shown as an empty result.
    toolCallAsyncResultLabel: "later",
    asyncResultPendingLabel: "pending",
    // Their operation carried no invocation, so which call they answer is not
    // recorded. They are the Step's rather than guessed onto a call.
    unattributedAsyncResultsLabel: "Later, call unknown",
    // The Agent's own block names. `data plane` and `control plane` stay in
    // English in both locales because they name kernel concepts a reader will
    // also meet in the prompt itself.
    sourceLineTemplate: "line {line}",
    outcomeUnknownLabel: "outcome unknown",
    finishReasonCutShortTemplate: "The model's response was cut short ({reason}).",
    // `_step_view` emits exactly `StepTerminalKind`'s four members plus
    // "active" for a Step whose terminal has not committed yet. Read by the
    // header's own status word, shown only when the Step is not a plain
    // completion.
    stepStatusActive: "Active",
    stepStatusCompleted: "Completed",
    stepStatusFailed: "Failed",
    stepStatusError: "Error",
    stepStatusCancelled: "Cancelled",
    stepStatusPartial: "Continues",
    stepStatusInterrupted: "Interrupted",
    // `OperationOutcome`: the closed set of ways one operation can end. Read
    // by a Tool call row, an unattributed async result, and a Work Item's own
    // attributed executions — one authority for the same recorded word.
    operationOutcomeSucceeded: "Succeeded",
    operationOutcomeFailed: "Failed",
    operationOutcomeTimedOut: "Timed out",
    operationOutcomeCancelled: "Cancelled",
    operationOutcomeUnknown: "Outcome unknown",
  },
  identityChip: {
    copied: "Copied",
  },
  dataPlane: {
    // The count is its own slot beside the title — a reader comparing
    // sections reads one column rather than parsing a title. The title
    // itself is `<Term term="value" />` at each call site, not a catalog
    // string: introducing the word is this section's job.
    variablesCountTemplate: "{count} names",
    handlesCountTemplate: "{count} bound",
    // What the sandbox measured for the whole namespace.
    variableMemoryTotalTemplate: "{size} resident",
    // A variable's share of that total, and the per-variable threshold past
    // which the Agent's own Variables section advises externalizing. The two
    // are separate knowledge: one is a share of the namespace, the other bounds
    // a single value.
    variableSharePercentTemplate: "{percent}%",
    variableShareTooltipTemplate: "{percent}% of the {total} this Run holds in variables",
    variableStatisticsHeading: "Statistics",
    variableObservedLabel: "Observed at",
    variableObservedStepTemplate: "Step {step}",
    variableOversizedLabel: "Externalization guidance",
    variableOversizedMark: "externalize",
    variableOversizedTooltipTemplate:
      "Past {threshold} resident, the Agent's own Variables section advises writing this value out to a file.",
    // The Task-wide reverse index (#16): who wrote this name and when, and
    // who has read it since. Creation and last write are independent
    // recorded facts, so each states its own absence rather than one
    // implying the other.
    variableProvenanceHeading: "Provenance",
    variableCreatedAtStepTemplate: "Created at Step {step}",
    variableCreatedBeforeHistoryLabel: "Created before recorded history",
    variableLastWrittenAtStepTemplate: "Last written at Step {step}",
    variableNoRecordedWriteLabel: "No recorded write",
    variableWriteCountTemplate: "written {count} times",
    variableRemovedAtStepTemplate: "Removed at Step {step}",
    variableStillInScopeLabel: "Still in scope",
    // Stated only where both ends of the span were recorded (creation and
    // removal); a name still in scope has no recorded end, so no span is
    // ever computed for one.
    variableLifespanTemplate: "in scope for {duration}",
    variableReadsHeading: "Read by",
    // Read-tracking observes subscript reads (`ns[name]`) only; a read
    // through `dict.get`, `in` or `.items()` bypasses it and is not counted,
    // so an absent or short list here is not proof nothing else read it.
    variableReadCoverageNote:
      "Only subscript reads (ns[\"name\"]) are recorded; dict.get(), in, and .items() bypass this and are not counted.",
    variableReadStepCountTemplate: "{count} Steps read this",
    variableNoRecordedReadsLabel: "No recorded reads",
    functionsCountTemplate: "{count} defined",
    // The band: this page's own block, as the sections it is made of, with the
    // two quantities that bound it. Characters throughout — the token totals a
    // Task reports are the whole prompt's and are never split per section.
    charactersTemplate: "{count} chars",
    // A Step whose completion carried no intent line states that absence
    // rather than borrowing the first line of its code. Shared with
    // FlowStepRow.tsx's own "no intent recorded" reading of a Step.
    codeHistoryIntentAbsent: "Not recorded",
    // The compactable prefix always starts at Step 0 (the recorded compaction
    // header does the same), so only the end of the range is a variable.
    codeHistoryCompactedRangeTemplate: "Steps 1–{end} · compacted",
    codeHistoryCompactedHintTemplate:
      'Retrieve the exact code with task.search(query=…, target="action").',
    sectionEmptyNote: "Not generated this run.",
  },
  taskCanvas: {
    workPhaseReady: "Ready",
    workPhaseReadyBlocked: "Blocked",
    workPhaseReadyBlockedByCancelled: "Blocked by cancelled work",
    workPhaseReadyNotRunnable: "Not runnable",
    workPhaseActive: "Active",
    workPhaseWaiting: "Waiting",
    workPhaseWaitingDeadline: "Waiting for a deadline",
    workPhaseWaitingMessage: "Waiting for a message",
    workPhaseCompleted: "Completed",
    workPhaseCancelled: "Cancelled",
    stepModeCompression: "Compression",
    stepModeMaintenance: "Maintenance",
    loadingHandles: "Loading Handles",
    lastReadAtTemplate: "Last read {time}",
    workRefRoleInput: "input",
    workRefRoleEvidence: "evidence",
    workRefRoleProvenance: "provenance",
    workRefRoleOutput: "output",
    workRefRoleStepAttribution: "step attribution",
    noHandlesHeading: "No recorded Handles",
    noHandlesBody: "A Handle appears when a Step records a Run-owned snapshot of it.",
    observedAtStepTemplate: "observed at Step {stepIdx}",
    handleObservedHeading: "Recorded observation",
    handleObservedAtField: "Observed at",
    handleContractHeading: "What this Handle is",
    handleMethodsHeading: "Methods",
    handleMethodNotInPrompt: "Not in agent prompt",
    handleNoProtocols:
      "This Handle declares no protocol. What it offers is its own methods.",
    handleProtocolUnknown: "It declares a capability this surface cannot name yet.",
    handleProtocolAsyncResult: "Its result arrives later, and can be awaited.",
    handleProtocolCancellable: "It can be cancelled before it finishes.",
    handleProtocolHistorical: "It keeps a history that can be read back.",
    handleProtocolInteractionEndpoint: "It carries an exchange with a person.",
    handleProtocolMessageEndpoint: "It sends and receives messages.",
    handleProtocolObservable: "It reports its progress while it runs.",
    handleProtocolReplyAnchor: "A reply can be addressed back to it.",
    handleProtocolSession: "It stays open until it is closed.",
    handleLifecycleField: "Lifecycle",
    handleLifecycleUnknown: "Its lifecycle is one this surface cannot name yet.",
    handleLifecycleDurableControl:
      "A kernel-persisted object that outlives the Python runtime.",
    handleLifecycleLogicalView: "A derived view, meaningless to resurrect.",
    handleLifecycleResource:
      "An external object a host driver owns, reclaimed after a runtime restart.",
    handleStatePresent: "Present",
    handleStatePresentAction: "The authority answered about this identity — keep using the name.",
    handleStateOpen: "Open",
    handleStateOpenAction: "The session accepts work — use it.",
    handleStatePending: "Pending",
    handleStatePendingAction: "No ending has arrived yet — wait for the ready notice.",
    handleStateGone: "Gone",
    handleStateGoneAction: "The authority says no such object exists — stop referring to it.",
    handleStateUnknown: "Unknown",
    handleStateUnknownAction: "No authority could be reached — the reference may still be live.",
    handleStateClosed: "Closed",
    handleStateClosedAction: "Its owner ended it — start no further work through it.",
    handleStateCrashed: "Crashed",
    handleStateCrashedAction: "It died without being asked to — acquire a new one.",
    handleStateCompleted: "Completed",
    handleStateCompletedAction: "It ended leaving something to read — read the result.",
    handleStateCancelled: "Cancelled",
    handleStateCancelledAction: "It was stopped and owes nothing — get() raises rather than answers.",
    handleUnavailable: "This Handle is not present in the selected recorded page.",
    variableUnavailable: "This Variable is not present in the selected recorded page.",
    stepDetailHeading: "Step Detail",
    actionAdded: "Added",
    actionCreated: "Created",
    actionStarted: "Started",
    actionRevised: "Revised",
    actionCompleted: "Completed",
    actionCancelled: "Cancelled",
    actionRemoved: "Removed",
    actionWaitRegistered: "Wait registered",
    actionWaitResolved: "Wait resolved",
    workItemFallback: "Work item",
  },
} as const;
