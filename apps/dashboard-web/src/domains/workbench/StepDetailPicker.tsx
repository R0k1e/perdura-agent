import { Cluster, Grid, Row, Text } from "@/primitives/StyleUtilities";
import { memo, useCallback, useDeferredValue, useEffect, useLayoutEffect, useMemo, useRef, useState, type KeyboardEvent, type RefObject } from "react";
import { t } from "@/infra/i18n/t";
import { Button } from "@/primitives/Button";
import { LoadingIndicator } from "@/primitives/LoadingIndicator";
import { SearchField } from "@/primitives/SearchField";
import { StatusDot } from "@/primitives/StatusDot";
import { formatTokenCount } from "./format";
import { filterStepRows, type StepListFilter, type StepListRow } from "./stepDetailModel";

const FILTERS: readonly { key: StepListFilter; label: () => string }[] = [
  { key: "all", label: () => t("workbench.stepDialog.filterAll") },
  { key: "failed", label: () => t("workbench.stepDialog.filterFailed") },
  { key: "waiting", label: () => t("workbench.stepDialog.filterWaiting") },
];

// How close to the loaded end a scroll asks for the next page.
const NEXT_PAGE_SCROLL_MARGIN = 240;

const StepPickerRow = memo(function StepPickerRow({ row, current, onPick }: { row: StepListRow; current: boolean; onPick: (stepId: string) => void }) {
  return (
    <li>
      <Grid as="button" align="center" columns="implicit" gap="normal" aria-current={current ? "step" : undefined} className={`step-picker-row${current ? " is-current" : ""}`} data-step-row={row.stepId} onClick={() => onPick(row.stepId)} tabIndex={current ? 0 : -1} type="button">
        <Text role="metadata" className="step-picker-number">{row.number}</Text>
        <StatusDot tone={row.tone} />
        <Text truncate className="step-picker-label">{row.label}</Text>
        <Text role="metadata" className="step-picker-tokens">{formatTokenCount(row.tokens)}</Text>
      </Grid>
    </li>
  );
});

/**
 * The step list. Its rows come only from the paged Step records. Pages load as a
 * reader needs them: up to the current Step on opening, on nearing the loaded
 * end, and all of them once a search or filter must answer for the whole Run.
 */
export function StepDetailPicker({ rows, currentStepId, hasNextPage, isFetching, isError, onFetchNextPage, onPick, onClose, triggerRef }: {
  rows: readonly StepListRow[];
  currentStepId: string;
  hasNextPage: boolean;
  isFetching: boolean;
  isError: boolean;
  onFetchNextPage: () => void;
  onPick: (stepId: string) => void;
  onClose: () => void;
  triggerRef: RefObject<HTMLElement | null>;
}) {
  const [query, setQuery] = useState("");
  const [filter, setFilter] = useState<StepListFilter>("all");
  const deferredQuery = useDeferredValue(query);
  const rootRef = useRef<HTMLDivElement | null>(null);
  const listRef = useRef<HTMLUListElement | null>(null);
  const inputRef = useRef<HTMLInputElement | null>(null);
  const scrolledToCurrent = useRef(false);
  const visible = useMemo(() => filterStepRows(rows, deferredQuery, filter), [rows, deferredQuery, filter]);
  const currentLoaded = useMemo(() => rows.some((row) => row.stepId === currentStepId), [rows, currentStepId]);
  const answersForWholeRun = deferredQuery.trim() !== "" || filter !== "all";
  const canFetch = hasNextPage && !isFetching && !isError;

  useEffect(() => {
    if (canFetch && (answersForWholeRun || !currentLoaded)) onFetchNextPage();
  }, [answersForWholeRun, canFetch, currentLoaded, onFetchNextPage]);

  useEffect(() => { inputRef.current?.focus(); }, []);

  useLayoutEffect(() => {
    if (scrolledToCurrent.current || !currentLoaded) return;
    const list = listRef.current;
    // The row's list item: its height holds while the browser skips the row, and
    // containment makes it the row's offset parent, so positions are read as boxes.
    const item = list?.querySelector<HTMLElement>('[aria-current="step"]')?.parentElement;
    if (list === null || list === undefined || item === null || item === undefined) return;
    scrolledToCurrent.current = true;
    // Assigned rather than `scrollIntoView`, which also scrolls the clipped
    // ancestors of a dialog.
    const itemBox = item.getBoundingClientRect();
    list.scrollTop += itemBox.top - list.getBoundingClientRect().top - (list.clientHeight - itemBox.height) / 2;
  }, [currentLoaded, visible]);

  useEffect(() => {
    const dismiss = (event: PointerEvent) => {
      const target = event.target;
      if (!(target instanceof Node) || rootRef.current?.contains(target) === true || triggerRef.current?.contains(target) === true) return;
      onClose();
    };
    document.addEventListener("pointerdown", dismiss);
    return () => document.removeEventListener("pointerdown", dismiss);
  }, [onClose, triggerRef]);

  const moveFocus = useCallback((from: Element | null, direction: 1 | -1) => {
    const rowsInList = [...(listRef.current?.querySelectorAll<HTMLElement>("[data-step-row]") ?? [])];
    if (rowsInList.length === 0) return;
    const index = from === null ? -1 : rowsInList.indexOf(from as HTMLElement);
    if (index + direction < 0 && direction === -1) { inputRef.current?.focus(); return; }
    rowsInList[Math.min(rowsInList.length - 1, index + direction)]?.focus();
  }, []);

  function onKeyDown(event: KeyboardEvent<HTMLDivElement>) {
    if (event.key === "Escape") {
      // Marked handled so the dialog's own Escape leaves the dialog open.
      event.preventDefault();
      onClose();
      triggerRef.current?.focus();
      return;
    }
    if (event.key === "ArrowDown" || event.key === "ArrowUp") {
      event.preventDefault();
      moveFocus(document.activeElement === inputRef.current ? null : document.activeElement, event.key === "ArrowDown" ? 1 : -1);
    }
  }

  return (
    <Grid columns="implicit" className="step-picker" onKeyDown={onKeyDown} ref={rootRef}>
      <Cluster wrap="nowrap" gap="tight" className="step-picker-filters">
        <SearchField
          ariaLabel={t("workbench.stepDialog.searchPlaceholder")}
          clearAriaLabel={t("workbench.stepDialog.searchClear")}
          inputRef={inputRef}
          onChange={(event) => setQuery(event.target.value)}
          onClear={() => setQuery("")}
          placeholder={t("workbench.stepDialog.searchPlaceholder")}
          value={query}
        />
        {FILTERS.map((item) => (
          <Button aria-pressed={filter === item.key} className="step-picker-filter" key={item.key} onClick={() => setFilter(item.key)} size="sm" variant="ghost">{item.label()}</Button>
        ))}
      </Cluster>
      <ul
        className="step-picker-list"
        onScroll={(event) => {
          const list = event.currentTarget;
          if (canFetch && list.scrollHeight - list.scrollTop - list.clientHeight < NEXT_PAGE_SCROLL_MARGIN) onFetchNextPage();
        }}
        ref={listRef}
      >
        {visible.map((row) => <StepPickerRow current={row.stepId === currentStepId} key={row.stepId} onPick={onPick} row={row} />)}
        {visible.length === 0 && !hasNextPage && !isFetching ? <Row as="li" align="center" gap="normal" className="perdura-text-supporting step-empty step-picker-empty">{t("workbench.stepDialog.noMatch")}</Row> : null}
        {isFetching ? <Row as="li" align="center" gap="normal" className="step-picker-status"><LoadingIndicator label={t("workbench.stepDialog.loadingSteps")} /></Row> : null}
        {isError ? <Row as="li" align="center" gap="normal" className="step-picker-status"><Text role="supporting" className="step-empty is-error">{t("workbench.stepDialog.stepsLoadFailed")}</Text><Button onClick={onFetchNextPage} size="sm" variant="link">{t("personal.retry")}</Button></Row> : null}
      </ul>
    </Grid>
  );
}
