import { Inline, Text } from "@/primitives/StyleUtilities";
import type { TranslationKey } from "@/infra/i18n";
import { t } from "@/infra/i18n/t";
import type { LeafCardTone } from "@/primitives/LeafCard";

const HANDLE_STATE_LABEL_KEYS: Readonly<Record<string, TranslationKey>> = {
  present: "workbench.namespace.handleState.present",
  open: "workbench.namespace.handleState.open",
  pending: "workbench.namespace.handleState.pending",
  gone: "workbench.namespace.handleState.gone",
  unknown: "workbench.namespace.handleState.unknown",
  closed: "workbench.namespace.handleState.closed",
  crashed: "workbench.namespace.handleState.crashed",
  completed: "workbench.namespace.handleState.completed",
  cancelled: "workbench.namespace.handleState.cancelled",
};

const HANDLE_OUTCOME_LABEL_KEYS: Readonly<Record<string, TranslationKey>> = {
  succeeded: "workbench.codeRun.operationOutcome.succeeded",
  failed: "workbench.codeRun.operationOutcome.failed",
  timed_out: "workbench.codeRun.operationOutcome.timed_out",
  cancelled: "workbench.codeRun.operationOutcome.cancelled",
  outcome_unknown: "workbench.codeRun.operationOutcome.outcome_unknown",
};

const HANDLE_STATE_TONES: Readonly<Record<string, LeafCardTone>> = {
  present: "active",
  open: "active",
  pending: "wait",
  gone: "danger",
  unknown: "wait",
  closed: "neutral",
  crashed: "danger",
  completed: "done",
  cancelled: "neutral",
  succeeded: "done",
  failed: "danger",
  timed_out: "danger",
  outcome_unknown: "wait",
};

const CAPABILITY_LABEL_KEYS: Readonly<Record<"reference" | "session" | "result" | "outcome", TranslationKey>> = {
  reference: "workbench.namespace.handleCapability.reference",
  session: "workbench.namespace.handleCapability.session",
  result: "workbench.namespace.handleCapability.result",
  outcome: "workbench.namespace.handleCapability.outcome",
};

export type HandleChipState = Readonly<{
  reference: string;
  session: string | null | undefined;
  result: string | null | undefined;
  operationOutcome?: string | null | undefined;
}>;

/** Capability state chips for a Handle, pairing tone and explicit text label. */
export function HandleStateChips({ state }: { state: HandleChipState }) {
  const entries: { readonly capability: "reference" | "session" | "result" | "outcome"; readonly value: string }[] = [
    { capability: "reference", value: state.reference },
  ];
  if (state.session != null) {
    entries.push({ capability: "session", value: state.session });
  }
  if (state.result != null) {
    entries.push({ capability: "result", value: state.result });
  }
  if (state.operationOutcome != null) {
    entries.push({ capability: "outcome", value: state.operationOutcome });
  }
  return (
    <Inline as="span" align="center" gap="tight" className="handle-state-chips">
      {entries.map(({ capability, value }) => (
        <Inline
          as="small"
          align="center"
          gap="tight"
          className={`badge is-${HANDLE_STATE_TONES[value] ?? "neutral"}`}
          data-handle-capability={capability}
          data-handle-state={value}
          key={`${capability}:${value}`}
        >
          <Text role="metadata" className="handle-state-capability">
            {t(CAPABILITY_LABEL_KEYS[capability])}
          </Text>
          {capability === "outcome"
            ? t(HANDLE_OUTCOME_LABEL_KEYS[value] ?? "workbench.namespace.handleState.unknown")
            : t(HANDLE_STATE_LABEL_KEYS[value] ?? "workbench.namespace.handleState.unknown")}
        </Inline>
      ))}
    </Inline>
  );
}
