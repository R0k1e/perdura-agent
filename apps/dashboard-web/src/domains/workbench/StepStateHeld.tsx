import { Grid, Inline, Row, Text } from "@/primitives/StyleUtilities";
import type { ReactNode } from "react";
import type { DashboardStepFullContextView } from "@/generated/ui/schemas";
import { t } from "@/infra/i18n/t";
import { VariableMemoryNote } from "./DataPlaneEntry";
import { whenTruncated } from "@/primitives/tooltip";

type Mark = "new" | "changed" | "removed";

const MARK_KEYS = {
  new: "workbench.stepDialog.markNew",
  changed: "workbench.stepDialog.markChanged",
  removed: "workbench.stepDialog.markRemoved",
} as const;

// The recorded diff's own kinds, read as the mark a held row carries.
const DIFF_MARKS: Readonly<Record<string, Mark>> = { added: "new", changed: "changed", removed: "removed" };

type HeldRow = Readonly<{
  name: string;
  preview: string;
  type: string;
  mark: Mark | null;
  // Present only for a name the snapshot taken as this Step began holds: its
  // own dialog reads that snapshot, so a name this Step added has none.
  onOpen?: () => void;
}>;

/**
 * Rows of one kind: every name the snapshot held, marked from this Step's
 * recorded diff, and the names the Step added, first and marked new. A changed
 * name reads the value it changed to.
 */
function heldRows<Live, Diff extends { public_path: string; kind: string }>(
  live: readonly Live[],
  diff: readonly Diff[],
  liveRow: (item: Live) => Omit<HeldRow, "mark">,
  diffRow: (item: Diff) => Pick<HeldRow, "preview" | "type"> | null,
): readonly HeldRow[] {
  const changes = new Map(diff.map((item) => [item.public_path, item]));
  const held = live.map(liveRow).map((row): HeldRow => {
    const change = changes.get(row.name);
    const current = change === undefined || change.kind === "removed" ? null : diffRow(change);
    return { ...row, ...(current ?? {}), mark: change === undefined ? null : DIFF_MARKS[change.kind] ?? "changed" };
  });
  const names = new Set(held.map((row) => row.name));
  const added = diff.filter((item) => !names.has(item.public_path)).flatMap((item): HeldRow[] => {
    const current = diffRow(item);
    return current === null ? [] : [{ name: item.public_path, ...current, mark: DIFF_MARKS[item.kind] ?? "changed" }];
  });
  return [...added, ...held];
}

function HeldValueRow({ row }: { row: HeldRow }) {
  const content = (
    <>
      <code className="step-held-name" {...whenTruncated()}>{row.name}</code>
      <span className="step-held-preview" {...whenTruncated()}>{row.preview}</span>
      <Inline as="span" gap="tight" className="step-held-type">
        {row.mark === null ? null : <span className={`step-held-mark is-${row.mark}`}>{t(MARK_KEYS[row.mark])}</span>}
        {row.type}
      </Inline>
    </>
  );
  return row.onOpen === undefined
    ? <Grid align="baseline" columns="implicit" gap="normal" className="step-held-row">{content}</Grid>
    : <Grid as="button" align="baseline" columns="implicit" gap="normal" className="step-held-row" onClick={row.onOpen} type="button">{content}</Grid>;
}

function HeldList({ label, rows, before }: { label: string; rows: readonly HeldRow[]; before?: ReactNode }) {
  if (rows.length === 0) return null;
  return (
    <Grid columns="single" gap="0" className="step-held-list">
      <Text as="div" role="metadata" className="step-held-label">{label}</Text>
      {before}
      {rows.map((row) => <HeldValueRow key={row.name} row={row} />)}
    </Grid>
  );
}

/**
 * What this Step held: its variables and Handles in separate lists, with
 * functions when it defined any, each row marked with what this Step did to it.
 */
export function StepStateHeld({
  context,
  state,
  onOpenHandle,
  onOpenVariable,
}: {
  context: DashboardStepFullContextView | null;
  state: ReactNode;
  onOpenHandle?: (publicPath: string) => void;
  onOpenVariable?: (publicPath: string) => void;
}) {
  const variables = heldRows(
    context?.live_variables ?? [],
    context?.variables_diff?.items ?? [],
    (variable) => ({
      name: variable.public_path,
      preview: variable.bounded_value_excerpt,
      type: variable.value_type,
      onOpen: onOpenVariable === undefined ? undefined : () => onOpenVariable(variable.public_path),
    }),
    (item) => (item.current_excerpt == null ? null : { preview: item.current_excerpt, type: item.type_label }),
  );
  const handles = heldRows(
    context?.live_handles ?? [],
    context?.handles_diff?.items ?? [],
    (handle) => ({
      name: handle.public_path,
      preview: handle.state.summary,
      type: handle.handle_type,
      onOpen: onOpenHandle === undefined ? undefined : () => onOpenHandle(handle.public_path),
    }),
    (item) => (item.current == null ? null : { preview: item.current.state.summary, type: item.current.handle_type }),
  );
  const functions: readonly HeldRow[] = (context?.live_functions ?? []).map((fn) => ({
    name: `${fn.public_path}${fn.signature}`,
    preview: fn.documentation_summary,
    type: fn.is_coroutine ? "async def" : "def",
    mark: null,
  }));
  return (
    <Grid as="section" columns="single" gap="tight" className="step-run-section step-state-held">
      <Row as="h3" gap="normal" className="perdura-text-label perdura-text-semibold step-run-heading">
        {t("workbench.stepDetailInspector.observationHeading")}
        <small>{t("workbench.stepDetailInspector.observationCountTemplate", { functions: functions.length, variables: variables.length, handles: handles.length })}</small>
      </Row>
      {state}
      <HeldList before={<VariableMemoryNote memory={context?.variable_memory ?? null} />} label={t("workbench.stepDialog.stateVariables")} rows={variables} />
      <HeldList label={t("workbench.stepDialog.stateFunctions")} rows={functions} />
      <HeldList label={t("workbench.stepDialog.stateHandles")} rows={handles} />
    </Grid>
  );
}
