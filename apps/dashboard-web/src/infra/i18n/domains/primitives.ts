// UI copy for the primitives domain. Keep keys grouped by component/section; values are
// plain strings with {param} placeholders (no concatenation) — see infra/i18n/t.ts.
export const primitives = {
  healthOutput: { fullOutput: "Full output" },
  healthStatus: { ok: "ok", warning: "warning", failed: "failed", unknown: "unknown" },
  allItems: "All {count} items",
  moreItems: "Show {count} more",
  moreItemsWithoutCount: "Show more",

  openList: "Open full list",
  loadMoreItems: "Load more items",
  appDialog: {
    currentView: "Preview layout: {view}",
    moreActions: "More actions",
    closeSidePreview: "Close preview and return to the conversation",
    closeButton: "Close dialog",
    viewGroup: "Preview layout",
    viewSide: "Side panel",
    viewCentred: "Centred",
    viewFull: "Full page",
  },
  span: { days: "{count}d", hours: "{count}h", minutes: "{count}m", seconds: "{count}s", underSecond: "<1s" },
  byteSize: {
    bytes: "{value} B",
    kilobytes: "{value} KB",
    megabytes: "{value} MB",
    gigabytes: "{value} GB",
  },
  confirmDialog: {
    cancelButton: "Cancel",
    workingButton: "Working",
  },
  codeBlock: {
    wrapToggle: "Word wrap (Alt+Z)", copyButton: "Copy code",
  },
  markdownBlock: {
    viewSourceButton: "Source",
    viewRenderedButton: "Rendered",
  },
  // A bounded body offers this only where it is actually cut, so a section that
  // fits carries no control at all.
  clampedBlock: {
    showAll: "Show all",
    showLess: "Show less",
  },
  // A recorded value reads as the names and values it carries. An empty
  // container is a recorded fact and keeps a row, so each absence is named
  // rather than rendered as nothing.
  recordedValue: {
    nullLabel: "null",
  },
  promptComposition: {
    charactersTemplate: "{count} characters",
    grewTemplate: "+{count}",
    shrankTemplate: "−{count}",
    segmentTooltipTemplate: "{label} — {count} characters, {percent}% of the prompt",
    segmentDrillTooltipTemplate:
      "{label} — {count} characters, {percent}% of the prompt · open its sections",
    drillHeadingTemplate: "{label}, by section",
    // A retained turn states the two figures it recorded, never a total that
    // would hide which half of the turn is filling the context.
    turnTooltipTemplate: "Step {step} — {read} in, {wrote} out",
    // A turn that recorded no completion says so: it is not a completion of
    // zero characters, and the two must not read alike.
    turnUnansweredTooltipTemplate: "Step {step} — {read} in, no completion recorded",
    currentMailboxTooltipTemplate: "This Step's mailbox — {count} characters",
    separatorTooltipTemplate: "Joins between the pieces — {count} characters",
    // The routing prefix: a requested boundary, not a reported hit.
    boundaryRoutingLabel: "routing prefix",
    boundaryRoutingTooltipTemplate:
      "Routing prefix — {count} characters this request keys its cache entry on, not how far a cache hit reached",
    // The later boundary ending immediately after Code History. It never
    // contributes to the cache key.
    boundaryExtendedLabel: "cache range",
    boundaryExtendedTooltipTemplate:
      "Cache range — {count} characters requested as cacheable through Code History, not how far a cache hit reached",
    // The boundary ending at the last retained turn, immediately before the
    // current user message (PROMPT-TAIL-003). It never contributes to the
    // cache key either.
    boundaryRetainedTailLabel: "retained tail",
    boundaryRetainedTailTooltipTemplate:
      "Retained tail — {count} characters requested as cacheable through the last retained turn, not how far a cache hit reached",
  },
  settingsDisplay: {
    copyValueButton: "Copy {label}",
  },
  scopedValue: {
    default: "{value} (default)",
    inherited: "{value} (inherit)",
    unset: "Unset",
  },
  timezonePicker: {
    noMatches: "No matching timezones",
    searchLabel: "Search timezones",
  },
  // The one placeholder every timestamp formatter in `timeFormat.ts` falls
  // back to when it has nothing to render — a `null` value, a non-positive
  // number, or anything else that fails to name a moment in time.
  timeFormat: {
    unrecorded: "not recorded",
  },
} as const;
