import { Row } from "@/primitives/StyleUtilities";
import { t } from "@/infra/i18n/t";
import { Button } from "@/primitives/Button";
import { FlowRowAffordance } from "./FlowRowAffordance";
import type { ChannelFlowSpawnRow } from "./flowRow";

// A Context spawning another Context. Interaction, not execution detail, so it
// renders in both densities.
//
// Activating it goes to that Context. A spawn row names a Context and nothing else,
// so the Context is the honest destination — its own overview, reached by moving
// there rather than by opening a layer over where the reader was, because a
// Context is a scope and no `InspectorFocusKind` member names one. It is
// deliberately not translated into one of the Context's Runs or files: that would
// open something the reader did not ask for. Where the host can reach nothing
// at all, `flowRowDestination` is never bound and the row renders as a
// statement rather than a control, which is the branch below.
export function FlowSpawnRow({
  row,
  onOpenSpawnedContext,
}: {
  row: ChannelFlowSpawnRow;
  onOpenSpawnedContext?: () => void;
}) {
  const label = t("chat.flow.spawn.label", { contextLabel: row.spawnedContextLabel });
  if (onOpenSpawnedContext === undefined) {
    return (
      <Row align="baseline" gap="tight-normal" className="perdura-text-metadata flow-spawn-row" data-flow-row-kind="spawn">
        <small className="flow-spawn-row-time">{row.sentAtLabel}</small>
        <span className="flow-spawn-row-label">{label}</span>
      </Row>
    );
  }
  return (
    <Row as={Button} align="baseline" gap="tight-normal"
      className="perdura-text-metadata flow-spawn-row"
      data-flow-row-kind="spawn"
      onClick={onOpenSpawnedContext}
      variant="row"
    >
      <small className="flow-spawn-row-time">{row.sentAtLabel}</small>
      <span className="flow-spawn-row-label">{label}</span>
      <FlowRowAffordance label={t("chat.flow.spawn.openContextAffordance")} />
    </Row>
  );
}
