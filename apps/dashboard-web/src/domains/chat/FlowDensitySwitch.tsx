import { Inline } from "@/primitives/StyleUtilities";
import { ChatCircleText, Rows } from "@phosphor-icons/react";
import { t } from "@/infra/i18n/t";
import { Button } from "@/primitives/Button";
import {
  FLOW_DENSITY_CONVERSATION_ONLY,
  FLOW_DENSITY_FULL_ACTIVITY,
  type FlowDensity,
} from "./flowRow";

// One track, one thumb sliding between two positions — not two buttons to click
// between (spec `density_is_one_sliding_control`:
// "control: a single sliding switch with two positions,
// separate_buttons_present: false"). A single `<button role="switch">` carries
// both the state and the interaction, so there is no second element whose
// presence could be mistaken for a pair of toggle buttons.
//
// `data-density` is the one thing real CSS needs to slide the thumb and to gate
// the transition behind `prefers-reduced-motion` — this file draws no pixels
// itself; the rules live in `src/styles/domains/chat.css`
// (`.flow-density-switch*`, reconciled against the interaction prototype's
// `.dsw`/`.dbb`).
//
// Each position carries both a mark and a word, and CSS picks which one it
// wears: a head narrow enough that these two words would spend the Task's own
// name shows the marks instead (`chat.css`'s `scope-head` container query).
// Both are always in the DOM, so the retreat is a paint decision with no width
// measurement, no observer and no second component here — and the switch stays
// one track with two positions either way, which is what the control is
// (spec `density_is_one_sliding_control`). The `aria-label` above is the whole
// control's accessible name and does not read these words at either width, so
// hiding them costs assistive technology nothing.
export function FlowDensitySwitch({
  density,
  onDensityChange,
}: {
  density: FlowDensity;
  onDensityChange: (next: FlowDensity) => void;
}) {
  const isFullActivity = density === FLOW_DENSITY_FULL_ACTIVITY;
  return (
    <Button
      aria-checked={isFullActivity}
      aria-label={t("chat.flow.density.label")}
      className="flow-density-switch"
      data-density={density}
      onClick={() =>
        onDensityChange(
          isFullActivity ? FLOW_DENSITY_CONVERSATION_ONLY : FLOW_DENSITY_FULL_ACTIVITY,
        )
      }
      role="switch"
      variant="row"
    >
      <Inline as="span" align="center" className="flow-density-switch-track">
        <span aria-hidden="true" className="flow-density-switch-thumb" />
        <Inline as="span" align="center" justify="center" className="flow-density-switch-label flow-density-switch-label--conversation">
          <ChatCircleText aria-hidden="true" className="flow-density-switch-mark" size={14} />
          <span className="flow-density-switch-word">
            {t("chat.flow.density.conversationOnly")}
          </span>
        </Inline>
        <Inline as="span" align="center" justify="center" className="flow-density-switch-label flow-density-switch-label--full">
          <Rows aria-hidden="true" className="flow-density-switch-mark" size={14} />
          <span className="flow-density-switch-word">{t("chat.flow.density.fullActivity")}</span>
        </Inline>
      </Inline>
    </Button>
  );
}
