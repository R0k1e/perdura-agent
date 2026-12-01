import { Cluster, Grid, Text } from "@/primitives/StyleUtilities";
import { useMemo, useState } from "react";
import type { DashboardRunStepView, DashboardStepFullContextView } from "@/generated/ui/schemas";
import { t } from "@/infra/i18n/t";
import { ListDisclosure } from "@/primitives/ListDisclosure";
import { DisclosureCaret } from "@/primitives/DisclosureCaret";
import { Button } from "@/primitives/Button";
import { HandleDeltaDetail, type WorkItemPresentation } from "./DataPlaneEntry";
import { stepChanges, type StepChange, type StepChangeKind } from "./stepDetailModel";
import { workTransitionLabel } from "./workItemBucket";
import { hint, whenTruncated } from "@/primitives/tooltip";

const VISIBLE_CHANGES = 5;

const CHANGE_MARK: Readonly<Record<StepChangeKind, string>> = { added: "+", changed: "~", removed: "−" };

function ChangeRow({ change, workItem }: { change: StepChange; workItem: WorkItemPresentation }) {
  const [open, setOpen] = useState(false);
  const { source } = change;
  // Only a Work Item leads elsewhere. A variable's or Handle's own dialog reads the
  // snapshot taken as this Step began, which predates the change this row states,
  // so those dialogs open from Run details, under the state the Step held.
  const openWorkItem = source.kind === "work" && workItem.onOpen !== undefined ? () => workItem.onOpen?.(source.workItemId) : undefined;
  return (
    <div className={`step-change is-${change.kind}${change.noise ? " is-noise" : ""}${open ? " is-open" : ""}`}>
      <Grid as="button" align="baseline" columns="implicit" gap="normal" aria-expanded={open} className="step-change-row perdura-disclosure-control" onClick={() => setOpen((value) => !value)} {...hint(change.typeLabel ?? undefined)} type="button">
        <span className="step-change-mark">{CHANGE_MARK[change.kind]}</span>
        <span className="step-change-name" {...whenTruncated()}>{change.name}</span>
        <span className="step-change-value">
          {change.kind === "changed" && change.previous !== null ? <s className="step-change-previous">{change.previous}</s> : null}
          <span>{change.current ?? change.previous}</span>
        </span>
        <DisclosureCaret chevron open={open} />
      </Grid>
      {open ? (
        <Cluster className="step-change-detail">
          {source.handle === undefined ? null : <HandleDeltaDetail item={source.handle} workItem={workItem} />}
          {change.typeLabel === null ? null : <span className="step-change-type">{change.typeLabel}</span>}
          {openWorkItem === undefined ? null : <Button variant="link" size="sm" onClick={openWorkItem}>{t("workbench.stepDialog.openChange")}</Button>}
        </Cluster>
      ) : null}
    </div>
  );
}

/** What this Step changed: the first few rows, and the rest behind one action. */
export function StepDetailChanges({ context, transitions, workItem }: {
  context: DashboardStepFullContextView | null;
  transitions: NonNullable<DashboardRunStepView["work_item_transitions"]>;
  workItem: WorkItemPresentation;
}) {
  const rows = useMemo(() => stepChanges(context, transitions, (transition) => ({
    name: workItem.displayName(transition.work_item_id),
    current: workTransitionLabel(transition.transition),
  })), [context, transitions, workItem]);
  const omitted = context?.handles_diff?.omitted_count ?? 0;
  if (rows.length === 0 && omitted === 0) {
    return <Text as="p" role="supporting" className="step-empty">{t(context?.namespace_diff_unavailable_reason == null ? "workbench.stepDialog.noChanges" : "workbench.stepDialog.changesNotRecorded")}</Text>;
  }
  const rest = rows.length - VISIBLE_CHANGES;
  return (
    <>
      {rows.slice(0, VISIBLE_CHANGES).map(change => <ChangeRow change={change} key={change.key} workItem={workItem} />)}
      {rest > 0 ? <ListDisclosure count={rest}>{
        rows.slice(VISIBLE_CHANGES).map(change => <ChangeRow change={change} key={change.key} workItem={workItem} />)
      }</ListDisclosure> : null}
      {omitted > 0 ? <Text as="p" role="supporting" className="step-empty">{t("workbench.stepDialog.changesOmitted", { count: omitted })}</Text> : null}
    </>
  );
}
