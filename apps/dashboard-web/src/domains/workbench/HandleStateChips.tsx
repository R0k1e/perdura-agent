import { Inline, Text } from "@/primitives/StyleUtilities";
import type { TranslationKey } from "@/infra/i18n";
import { t } from "@/infra/i18n/t";
import type { LeafCardTone } from "@/primitives/LeafCard";
import { tooltip } from "@/primitives/tooltip";
import { handleCapabilityStates, type HandleViewModel } from "./recordedStepModels";

// Each state's chip label, and the operator action its member documents.
// All declared capabilities are rendered; quiet states still
// describe the Handle and are not the same as an undeclared capability.
const HANDLE_STATE_LABEL_KEYS: Readonly<Record<string, TranslationKey>> = {
  present: "workbench.taskCanvas.handleStatePresent",
  open: "workbench.taskCanvas.handleStateOpen",
  pending: "workbench.taskCanvas.handleStatePending",
  gone: "workbench.taskCanvas.handleStateGone",
  unknown: "workbench.taskCanvas.handleStateUnknown",
  closed: "workbench.taskCanvas.handleStateClosed",
  crashed: "workbench.taskCanvas.handleStateCrashed",
  completed: "workbench.taskCanvas.handleStateCompleted",
  cancelled: "workbench.taskCanvas.handleStateCancelled",
};

const HANDLE_STATE_ACTION_KEYS: Readonly<Record<string, TranslationKey>> = {
  present: "workbench.taskCanvas.handleStatePresentAction",
  open: "workbench.taskCanvas.handleStateOpenAction",
  pending: "workbench.taskCanvas.handleStatePendingAction",
  gone: "workbench.taskCanvas.handleStateGoneAction",
  unknown: "workbench.taskCanvas.handleStateUnknownAction",
  closed: "workbench.taskCanvas.handleStateClosedAction",
  crashed: "workbench.taskCanvas.handleStateCrashedAction",
  completed: "workbench.taskCanvas.handleStateCompletedAction",
  cancelled: "workbench.taskCanvas.handleStateCancelledAction",
};

export const HANDLE_STATE_TONES: Readonly<Record<string, LeafCardTone>> = {
  present: "active",
  open: "active",
  pending: "wait",
  gone: "danger",
  unknown: "wait",
  closed: "neutral",
  crashed: "danger",
  completed: "done",
  cancelled: "neutral",
};

/**
 * What a Handle's capability states say, wherever they are shown — a Handle
 * rail row, a Handle's own detail, or a Step's Data Plane observation.
 * `handleCapabilityStates` remains the sole authority for which declared
 * states exist; this is the sole authority for what each one reads as.
 */
export function HandleStateChips({
  state,
}: {
  state: Pick<HandleViewModel, "reference" | "result" | "session">;
}) {
  const states = handleCapabilityStates(state);
  if (states.length === 0) {
    return null;
  }
  return (
    <Inline as="span" align="center" gap="tight" className="handle-state-chips">
      {states.map(({ capability, value }) => (
        <small
          className={`badge is-${HANDLE_STATE_TONES[value] ?? "neutral"}`}
          data-handle-capability={capability}
          data-handle-state={value}
          key={`${capability}:${value}`}
          {...tooltip(
            t(
              HANDLE_STATE_ACTION_KEYS[value] ??
                "workbench.taskCanvas.handleStateUnknownAction",
            ),
            "top",
          )}
        >
          <Text role="metadata" className="handle-state-capability">{capability}</Text>
          {t(HANDLE_STATE_LABEL_KEYS[value] ?? "workbench.taskCanvas.handleStateUnknown")}
        </small>
      ))}
    </Inline>
  );
}
