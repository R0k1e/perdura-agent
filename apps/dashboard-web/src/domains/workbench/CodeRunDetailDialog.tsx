import { Cluster, Row } from "@/primitives/StyleUtilities";
import { CaretLeft, CaretRight } from "@phosphor-icons/react";
import { useCallback, useEffect, useMemo, useRef, useState, type ReactNode, type RefObject } from "react";
import type { ContextFocus, ContextPage, ContextTarget } from "@/app/contextTarget";
import { useContextRunQuery } from "@/domains/personal/contextQueries";
import { useConnectionApi } from "@/app/useConnectionApi";
import type { DashboardCodeRunViewOutput } from "@/generated/ui/schemas";
import { interactionTitle } from "@/infra/i18n/systemLabels";
import { t } from "@/infra/i18n/t";
import { Button } from "@/primitives/Button";
import { AppDialog } from "@/primitives/dialog/AppDialog";
import { useCodeRun, useCodeRunNeighbours, useCodeRuns } from "./codeRunQueries";
import { ContextCodeRunDetail } from "./ContextCodeRunDetail";
import type { CodeRunDetailPaneKey } from "./CodeRunDetailBody";
import { CodeRunDetailPicker } from "./CodeRunDetailPicker";
import { codeRunLabel, codeRunListRows } from "./codeRunDetailModel";
import { codeRunNumber } from "@/infra/codeRunNumber";
import { whenTruncated } from "@/primitives/tooltip";

const TEXT_ENTRY = "input, textarea, select, [contenteditable='true'], [role='tab']";

/** The summary as title, the way through the Context's CodeRuns, and whatever opens from it. */
export function CodeRunDetailHead({ title, position, pickerOpen, onPrevious, onNext, onTogglePicker, headRef, triggerRef, children }: {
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
    <Row align="center" gap="normal" className="code-run-dialog-head" ref={headRef} tabIndex={-1}>
      <h2 {...whenTruncated()}>{title}</h2>
      <Cluster wrap="nowrap" gap="tight" className="code-run-dialog-nav">
        <Button aria-disabled={onPrevious === undefined} aria-label={t("workbench.codeRun.previous")} onClick={onPrevious} variant="icon"><CaretLeft size={15} /></Button>
        <Button aria-expanded={pickerOpen} aria-haspopup="true" className="code-run-dialog-position" onClick={onTogglePicker} ref={triggerRef} variant="ghost">{position}</Button>
        <Button aria-disabled={onNext === undefined} aria-label={t("workbench.codeRun.next")} onClick={onNext} variant="icon"><CaretRight size={15} /></Button>
      </Cluster>
      {children}
    </Row>
  );
}

/**
 * A CodeRun as one screen over the page it was opened from. Its number is its
 * place in the Context, and one short read around it answers neighbours and
 * total, so moving crosses Inferences without paging the Context; the list
 * reads its pages only once it is opened.
 */
export function CodeRunDetailDialog({ target, codeRunId, onNavigate, onClose, onSelectCodeRun, headerActions }: {
  target: ContextTarget;
  codeRunId: string;
  onNavigate: (target: ContextTarget, page?: ContextPage, focus?: ContextFocus | null) => void;
  onClose: () => void;
  onSelectCodeRun: (codeRunId: string, inferenceId: string | null) => void;
  headerActions?: ReactNode;
}) {
  const { api } = useConnectionApi(target.connectionId);
  const detail = useCodeRun(api, target, codeRunId);
  const [pickerOpen, setPickerOpen] = useState(false);
  const [pane, setPane] = useState<CodeRunDetailPaneKey>("output");
  const codeRuns = useCodeRuns(api, { ...target, inferenceId: null }, pickerOpen);
  const records = useMemo(() => codeRuns.data?.pages.flatMap((page) => page.items) ?? [], [codeRuns.data?.pages]);
  const rows = useMemo(() => codeRunListRows(records), [records]);

  const known = detail.data?.code_run ?? records.find((item) => item.code_run_id === codeRunId) ?? null;
  const inference = useContextRunQuery(api, { ...target, inferenceId: known?.inference_id ?? target.inferenceId });
  const number = known?.number ?? null;
  const around = useCodeRunNeighbours(api, target, number);
  const previous = number === null ? undefined : around.data?.items.find((item) => item.number === number - 1);
  const next = number === null ? undefined : around.data?.items.find((item) => item.number === number + 1);
  const ordinal = number === null ? t("app.router.pendingLabel") : t("personal.codeRunNumber", { number: codeRunNumber(number) });
  const title = known === null ? t("app.router.pendingLabel") : codeRunLabel(known);

  const triggerRef = useRef<HTMLButtonElement | null>(null);
  const headRef = useRef<HTMLDivElement | null>(null);
  const select = useCallback((owned: Pick<DashboardCodeRunViewOutput, "code_run_id" | "inference_id"> | undefined) => {
    if (owned === undefined) return;
    setPickerOpen(false);
    onSelectCodeRun(owned.code_run_id, owned.inference_id);
  }, [onSelectCodeRun]);
  const closePicker = useCallback(() => setPickerOpen(false), []);
  const fetchNextCodeRunPage = useCallback(() => { void codeRuns.fetchNextPage(); }, [codeRuns.fetchNextPage]);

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
    <CodeRunDetailHead
      headRef={headRef}
      onNext={next === undefined ? undefined : () => select(next)}
      onPrevious={previous === undefined ? undefined : () => select(previous)}
      onTogglePicker={() => setPickerOpen((open) => !open)}
      pickerOpen={pickerOpen}
      position={number === null || around.data === undefined ? ordinal : t("workbench.codeRun.position", { current: codeRunNumber(number), total: around.data.total })}
      title={title}
      triggerRef={triggerRef}
    >
      {pickerOpen ? (
        <CodeRunDetailPicker
          currentCodeRunId={codeRunId}
          hasNextPage={codeRuns.hasNextPage}
          isError={codeRuns.isError}
          isFetching={codeRuns.isFetching}
          onClose={closePicker}
          onFetchNextPage={fetchNextCodeRunPage}
          onPick={(id) => select(records.find((item) => item.code_run_id === id))}
          rows={rows}
          triggerRef={triggerRef}
        />
      ) : null}
    </CodeRunDetailHead>
  );

  return (
    <AppDialog
      headerActions={headerActions}
      bodyClassName="code-run-dialog-body"
      className="code-run-dialog"
      headerContent={head}
      initialFocusRef={headRef}
      onClose={onClose}
      open
      title={title}
    >
      <ContextCodeRunDetail codeRunId={codeRunId} inferenceName={inference.data === undefined ? null : interactionTitle(inference.data.inference.name)} key={codeRunId} onNavigate={onNavigate} onPaneChange={setPane} pane={pane} target={target} />
    </AppDialog>
  );
}
