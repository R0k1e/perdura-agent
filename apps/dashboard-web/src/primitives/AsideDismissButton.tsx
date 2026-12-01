import { Inline } from "@/primitives/StyleUtilities";
import { ArrowLeft, X } from "@phosphor-icons/react";
import { Button } from "@/primitives/Button";

/**
 * The dismiss control for whatever occupies a surface's aside slot.
 *
 * Dismissal is one action, so it is one control carrying two readings: Back
 * where the panel replaced the conversation, Close where it sits beside one.
 * Which reading applies is a fact about the placement the host resolved to, not
 * about the occupant, so the host's stylesheet chooses it and the unchosen
 * reading leaves the accessibility tree with it. What the reading is *called*
 * is the occupant's own fact, so each one names itself.
 *
 * Every occupant of an aside slot carries this. Without it the occupant is
 * unreachable as soon as the drawer covers the control that opened it.
 */
export function AsideDismissButton({
  backLabel,
  closeLabel,
  onDismiss,
}: {
  backLabel: string;
  closeLabel: string;
  onDismiss: () => void;
}) {
  return (
    <Button className="aside-dismiss" onClick={onDismiss} variant="row">
      <Inline as="span" className="aside-dismiss-affordance">
        <ArrowLeft aria-hidden="true" size={18} weight="bold" />
        <span className="sr-only">{backLabel}</span>
      </Inline>
      <Inline as="span" className="aside-dismiss-affordance is-close">
        <X aria-hidden="true" size={16} weight="bold" />
        <span className="sr-only">{closeLabel}</span>
      </Inline>
    </Button>
  );
}
