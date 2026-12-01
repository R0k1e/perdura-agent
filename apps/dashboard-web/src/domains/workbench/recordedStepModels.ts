import type { DashboardStepFullContextView, DashboardToolCallView, DashboardToolCallAsyncResultView } from "@/generated/ui/schemas";

export type HandleMethodViewModel = {
  description: string;
  name: string;
  promptVisible: boolean;
  signature: string;
};

export type HandleFactViewModel = {
  key: string;
  value: string;
};

/**
 * One recorded Handle, joined to what its Handle type declares about itself.
 *
 * `identity` and `details` are read under the keys the Handle named: identity
 * fields come from its declaration, and details are exactly what its projection
 * emitted. Nothing here is keyed off a `handleType` spelling, so a Handle this
 * instance no longer loads still reads as far as its observation allows.
 *
 * The three capability states are the whole state of a Handle. The recorded
 * `summary` is a mechanical join of exactly these, so it is not carried: one
 * knowledge, one representation.
 */
export type HandleViewModel = {
  description: string;
  details: readonly HandleFactViewModel[];
  handleType: string;
  identity: readonly HandleFactViewModel[];
  lifecycleKind: string;
  methods: readonly HandleMethodViewModel[];
  observedStepIdx: number;
  protocols: readonly string[];
  publicPath: string;
  /** Every Handle declares a reference capability, so this is never absent. */
  reference: string;
  resourceType: string;
  /** Null when the Handle declares no result capability — absence, not null state. */
  result: string | null;
  /** Null when the Handle declares no session capability. */
  session: string | null;
};

export type HandleCapabilityName = "reference" | "session" | "result";

export type HandleCapabilityState = Readonly<{
  capability: HandleCapabilityName;
  value: string;
}>;

/**
 * Every declared Handle capability is visible. A null field means the Handle
 * type did not declare that capability, not that it has an empty state.
 */
export function handleCapabilityStates(
  handle: Pick<HandleViewModel, "reference" | "result" | "session">,
): readonly HandleCapabilityState[] {
  const fields: readonly [HandleCapabilityName, string | null][] = [
    ["reference", handle.reference],
    ["session", handle.session],
    ["result", handle.result],
  ];
  return fields.flatMap(([capability, value]) =>
    value === null || value.length === 0 ? [] : [{ capability, value }],
  );
}

function displayFactValue(value: unknown): string {
  if (typeof value === "string") {
    return value;
  }
  if (typeof value === "number" || typeof value === "boolean") {
    return String(value);
  }
  if (value === null || value === undefined) {
    return "";
  }
  return JSON.stringify(value);
}

/** The declared identity fields that the recording actually carries, in order. */
function identityFacts(
  identityFields: readonly string[],
  identity: Readonly<Record<string, unknown>>,
): readonly HandleFactViewModel[] {
  return identityFields.flatMap((key) =>
    key in identity ? [{ key, value: displayFactValue(identity[key]) }] : [],
  );
}

/**
 * A Handle is projected only from a recorded full-context snapshot. An
 * unavailable snapshot yields no inventory; the UI must not reconstruct one
 * from current Files or a different Step.
 *
 * The declaration is joined by `handle_type` because a declaration is a fact
 * about the type. An observation whose type this instance no longer declares
 * keeps everything it recorded and claims no declaration it cannot show.
 */
export function toHandleViewModels(
  context: DashboardStepFullContextView | null | undefined,
): HandleViewModel[] {
  if (context?.availability !== "available" || context.live_handles === null || context.live_handles === undefined) {
    return [];
  }
  const contracts = new Map(
    (context.handle_contracts ?? []).map((contract) => [contract.handle_type, contract]),
  );
  return [...context.live_handles]
    .map((handle) => {
      const contract = contracts.get(handle.handle_type);
      // DISCLOSURE-RULES-002: disclosure is decided once per Handle type (its
      // declared tier), not per method -- every method of a "resident" Handle
      // carries its signature in the Agent prompt, and every method of a
      // "chain" Handle carries its name alone.
      const promptVisible = contract?.tier === "resident";
      return {
        description: contract?.description ?? "",
        details: Object.entries(handle.state.details ?? {}).map(([key, value]) => ({
          key,
          value: displayFactValue(value),
        })),
        handleType: handle.handle_type,
        identity: identityFacts(contract?.identity_fields ?? [], handle.state.identity),
        lifecycleKind: handle.lifecycle_kind,
        methods: (contract?.methods ?? []).map((method) => ({
          description: method.description,
          name: method.name,
          promptVisible,
          signature: method.signature,
        })),
        observedStepIdx: context.step_seq,
        protocols: contract?.protocols ?? [],
        publicPath: handle.public_path,
        reference: handle.state.reference,
        resourceType: contract?.resource_type ?? "",
        result: handle.state.result ?? null,
        session: handle.state.session ?? null,
      };
    })
    .sort((left, right) => left.publicPath.localeCompare(right.publicPath));
}

export function parseRecordedJson(excerpt: string): unknown {
  const trimmed = excerpt.trim();
  if (trimmed.length === 0) {
    return undefined;
  }
  try {
    return JSON.parse(trimmed) as unknown;
  } catch {
    // `undefined` is the one answer JSON cannot encode, so it is unambiguous
    // as "this excerpt is not a value" — `null` is a value the record may
    // genuinely carry.
    return undefined;
  }
}

/**
 * One recorded invocation, kept whole. `invocationKey` is the recorded identity
 * of that single call, so two calls of the same tool stay two rows and each
 * keeps its own payloads, duration, outcome and originating source line.
 */
export type ToolCallInvocationViewModel = {
  argsExcerpt: string;
  // Results that arrived after the call returned, joined to it by the
  // invocation the syscall was raised under.
  asyncResults: readonly DashboardToolCallAsyncResultView[];
  durationMs: number | null;
  errorSummary: string | null;
  invocationKey: string;
  name: string;
  outcomeUnknown: boolean;
  resultExcerpt: string;
  sourceLine: number | null;
  status: string;
};

function toToolCallInvocation(
  call: DashboardToolCallView,
): ToolCallInvocationViewModel {
  return {
    argsExcerpt: call.args_excerpt,
    asyncResults: call.async_results ?? [],
    durationMs: call.duration_ms ?? null,
    errorSummary: call.error_summary ?? null,
    invocationKey: call.invocation_key,
    name: call.name,
    outcomeUnknown: call.outcome_certainty === "may_have_run",
    resultExcerpt: call.result_excerpt,
    sourceLine: call.source_line ?? null,
    status: call.status,
  };
}

// Tool use is a plain tally of every call this Step made (any outcome, any
// read/write nature) — deliberately broader than the Agent-visible Code
// History `effects=` line, which only names successful, non-idempotent
// calls. The two are never presented as equivalent.
//
// Recorded order, one entry per invocation: a call is the unit the runtime
// recorded and the unit the reader opens, so nothing is folded into a
// per-name aggregate that would give two calls one identity.
export function toToolCallInvocations(
  toolCalls: readonly DashboardToolCallView[] | null | undefined,
): ToolCallInvocationViewModel[] {
  return (toolCalls ?? []).map(toToolCallInvocation);
}

