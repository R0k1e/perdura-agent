import { Cluster, Row } from "@/primitives/StyleUtilities";
import { CaretLeft, CaretRight } from "@phosphor-icons/react";
import { useCallback, useEffect, useMemo, useRef, useState, type ReactNode, type RefObject } from "react";
import type { ContextFocus, ContextPage, ContextTarget } from "@/app/contextTarget";
import { useContextRunQuery } from "@/domains/personal/contextQueries";
import { isLiveRun } from "@/domains/personal/pageStatus";
import { SourceUnavailable } from "@/domains/personal/ContextQueryView";
import { useRunExecutionStream } from "@/domains/personal/useRunExecutionStream";
import { t } from "@/infra/i18n/t";
import { Button } from "@/primitives/Button";
import { AppDialog } from "@/primitives/dialog/AppDialog";
import { useStepNeighbours, useWorkspaceSteps } from "./contextStepQueries";
import { useStepDetailReads } from "./ContextStepDetail";
import { StepDetailBody, type StepDetailPaneKey } from "./StepDetailBody";
import { StepDetailPicker } from "./StepDetailPicker";
import { stepListRows } from "./stepDetailModel";
import { stepNumber } from "@/infra/stepNumber";
import { whenTruncated } from "@/primitives/tooltip";

const TEXT_ENTRY = "input, textarea, select, [contenteditable='true'], [role='tab']";

/** The summary as title, the way through the workspace's Steps, and whatever opens from it. */
export function StepDetailHead({ title, position, pickerOpen, onPrevious, onNext, onTogglePicker, headRef, triggerRef, children }: {
  title: string;
  position: string;
  pickerOpen: boolean;
  onPrevious?: () => void;
  onNext?: () => void;
  onTogglePicker: () => void;
  headRef?: RefObject<HTMLDivElement | null>;
  triggerRef?: RefObject<HTMLButtonElement | null>;
  children?: ReactNode;
}) {
  return (
    <Row align="center" gap="normal" className="step-dialog-head" ref={headRef} tabIndex={-1}>
      <h2 {...whenTruncated()}>{title}</h2>
      <Cluster wrap="nowrap" gap="tight" className="step-dialog-nav">
        <Button aria-disabled={onPrevious === undefined} aria-label={t("workbench.stepDialog.previous")} onClick={onPrevious} variant="icon"><CaretLeft size={15} /></Button>
        <Button aria-expanded={pickerOpen} aria-haspopup="true" className="step-dialog-position" onClick={onTogglePicker} ref={triggerRef} variant="ghost">{position}</Button>
        <Button aria-disabled={onNext === undefined} aria-label={t("workbench.stepDialog.next")} onClick={onNext} variant="icon"><CaretRight size={15} /></Button>
      </Cluster>
      {children}
    </Row>
  );
}

/**
 * A recorded Step as one screen over the page it was opened from. Its number is
 * its place in the workspace's conversation, and one short read around it answers
 * neighbours and total, so stepping crosses Runs without paging the workspace; the
 * step list reads its pages only once it is opened.
 */
export function StepDetailDialog({ target, stepId, onNavigate, onClose, onSelectStep, headerActions }: {
  target: ContextTarget;
  stepId: string;
  onNavigate: (target: ContextTarget, page?: ContextPage, focus?: ContextFocus | null) => void;
  onClose: () => void;
  onSelectStep: (stepId: string, runId: string) => void;
  headerActions?: ReactNode;
}) {
  const { api, step, detail, context, recordedFileTouches, onOpenHandle, onOpenVariable, onOpenWorkItem } = useStepDetailReads(target, stepId, onNavigate);
  const run = useContextRunQuery(api, target);
  const [pickerOpen, setPickerOpen] = useState(false);
  const [pane, setPane] = useState<StepDetailPaneKey>("output");
  const steps = useWorkspaceSteps(api, target, pickerOpen);
  const runSummary = run.data?.run;
  useRunExecutionStream(runSummary !== undefined && isLiveRun(runSummary) ? api : null, target);

  const lastRunStepId = run.data?.steps.at(-1)?.step_id ?? null;
  const records = useMemo(() => steps.data?.pages.flatMap((page) => page.items) ?? [], [steps.data?.pages]);
  const rows = useMemo(() => stepListRows(
    records,
    runSummary === undefined ? null : { phase: runSummary.phase, lastStepId: lastRunStepId },
  ), [records, runSummary, lastRunStepId]);

  const record = step.data ?? null;
  const listed = records.find((item) => item.step_id === stepId);
  const known = record ?? listed ?? null;
  const summary = detail.data?.agent_summary ?? known?.agent_summary ?? null;
  const stepSeq = known?.step_seq ?? null;
  const around = useStepNeighbours(api, target, stepSeq);
  const previous = stepSeq === null ? undefined : around.data?.items.find((item) => item.step_seq === stepSeq - 1);
  const next = stepSeq === null ? undefined : around.data?.items.find((item) => item.step_seq === stepSeq + 1);
  const ordinal = stepSeq === null ? null : t("personal.stepNumber", { number: stepNumber(stepSeq) });
  const title = summary ?? ordinal ?? t("app.router.pendingLabel");

  const triggerRef = useRef<HTMLButtonElement | null>(null);
  const headRef = useRef<HTMLDivElement | null>(null);
  const select = useCallback((owned: Readonly<{ step_id: string; run_id: string }> | undefined) => {
    if (owned === undefined) return;
    setPickerOpen(false);
    onSelectStep(owned.step_id, owned.run_id);
  }, [onSelectStep]);
  const closePicker = useCallback(() => setPickerOpen(false), []);
  const fetchNextStepPage = useCallback(() => { void steps.fetchNextPage(); }, [steps.fetchNextPage]);

  useEffect(() => {
    const keydown = (event: KeyboardEvent) => {
      if ((event.key !== "ArrowLeft" && event.key !== "ArrowRight") || event.defaultPrevented || event.altKey || event.ctrlKey || event.metaKey || event.shiftKey || pickerOpen) return;
      const eventTarget = event.target;
      const own = headRef.current?.closest("[role='dialog']");
      // A dialog stacked above this one owns its own keys.
      if (eventTarget instanceof Element && eventTarget !== document.body && (eventTarget.closest("[role='dialog']") !== own || eventTarget.closest(TEXT_ENTRY) !== null)) return;
      event.preventDefault();
      select(event.key === "ArrowLeft" ? previous : next);
    };
    document.addEventListener("keydown", keydown);
    return () => document.removeEventListener("keydown", keydown);
  }, [next, pickerOpen, previous, select]);

  const head = (
    <StepDetailHead
      headRef={headRef}
      onNext={next === undefined ? undefined : () => select(next)}
      onPrevious={previous === undefined ? undefined : () => select(previous)}
      onTogglePicker={() => setPickerOpen((open) => !open)}
      pickerOpen={pickerOpen}
      position={stepSeq === null || around.data === undefined ? ordinal ?? t("app.router.pendingLabel") : t("workbench.stepDialog.position", { current: stepNumber(stepSeq), total: around.data.total })}
      title={title}
      triggerRef={triggerRef}
    >
      {pickerOpen ? (
        <StepDetailPicker
          currentStepId={stepId}
          hasNextPage={steps.hasNextPage}
          isError={steps.isError}
          isFetching={steps.isFetching}
          onClose={closePicker}
          onFetchNextPage={fetchNextStepPage}
          onPick={(id) => select(records.find((item) => item.step_id === id))}
          rows={rows}
          triggerRef={triggerRef}
        />
      ) : null}
    </StepDetailHead>
  );

  return (
    <AppDialog
      headerActions={headerActions}
      bodyClassName="step-dialog-body"
      className="step-dialog"
      headerContent={head}
      initialFocusRef={headRef}
      onClose={onClose}
      open
      title={title}
    >
      {api === null ? <SourceUnavailable /> : (
        <StepDetailBody connectionId={target.connectionId} detailQuery={detail} exactContextQuery={context} key={stepId} onOpenHandle={onOpenHandle} onOpenVariable={onOpenVariable} onOpenWorkItem={onOpenWorkItem} onPaneChange={setPane} pane={pane} recordedFileTouches={recordedFileTouches} runName={runSummary?.name ?? null} step={record} />
      )}
    </AppDialog>
  );
}
