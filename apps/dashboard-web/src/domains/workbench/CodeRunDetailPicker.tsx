import { Cluster, Grid, Row, Text } from "@/primitives/StyleUtilities";
import { memo, useCallback, useDeferredValue, useEffect, useLayoutEffect, useMemo, useRef, useState, type KeyboardEvent, type RefObject } from "react";
import { t } from "@/infra/i18n/t";
import { Button } from "@/primitives/Button";
import { LoadingIndicator } from "@/primitives/LoadingIndicator";
import { SearchField } from "@/primitives/SearchField";
import { StatusDot } from "@/primitives/StatusDot";
import { formatTokenCount } from "./format";
import { filterCodeRunRows, type CodeRunListFilter, type CodeRunListRow } from "./codeRunDetailModel";

const FILTERS: readonly { key: CodeRunListFilter; label: () => string }[] = [
  { key: "all", label: () => t("workbench.codeRun.filterAll") },
  { key: "failed", label: () => t("workbench.codeRun.filterFailed") },
  { key: "waiting", label: () => t("workbench.codeRun.filterWaiting") },
];

// How close to the loaded end a scroll asks for the next page.
const NEXT_PAGE_SCROLL_MARGIN = 240;

const CodeRunPickerRow = memo(function CodeRunPickerRow({ row, current, onPick }: { row: CodeRunListRow; current: boolean; onPick: (codeRunId: string) => void }) {
  return (
    <li>
      <Grid as="button" align="center" columns="implicit" gap="normal" aria-current={current ? "true" : undefined} className={`code-run-picker-row${current ? " is-current" : ""}`} data-code-run-row={row.codeRunId} onClick={() => onPick(row.codeRunId)} tabIndex={current ? 0 : -1} type="button">
        <Text role="metadata" className="code-run-picker-number">{row.number}</Text>
        <StatusDot tone={row.tone} />
        <Text truncate className="code-run-picker-label">{row.label}</Text>
        <Text role="metadata" className="code-run-picker-tokens">{formatTokenCount(row.tokens)}</Text>
      </Grid>
    </li>
  );
});

/**
 * The CodeRun list. Its rows come only from the paged CodeRun records. Pages load as a
 * reader needs them: up to the current CodeRun on opening, on nearing the loaded
 * end, and all of them once a search or filter must answer for the whole Context.
 */
export function CodeRunDetailPicker({ rows, currentCodeRunId, hasNextPage, isFetching, isError, onFetchNextPage, onPick, onClose, triggerRef }: {
  rows: readonly CodeRunListRow[];
  currentCodeRunId: string;
  hasNextPage: boolean;
  isFetching: boolean;
  isError: boolean;
  onFetchNextPage: () => void;
  onPick: (codeRunId: string) => void;
  onClose: () => void;
  triggerRef: RefObject<HTMLElement | null>;
}) {
  const [query, setQuery] = useState("");
  const [filter, setFilter] = useState<CodeRunListFilter>("all");
  const deferredQuery = useDeferredValue(query);
  const rootRef = useRef<HTMLDivElement | null>(null);
  const listRef = useRef<HTMLUListElement | null>(null);
  const inputRef = useRef<HTMLInputElement | null>(null);
  const scrolledToCurrent = useRef(false);
  const visible = useMemo(() => filterCodeRunRows(rows, deferredQuery, filter), [rows, deferredQuery, filter]);
  const currentLoaded = useMemo(() => rows.some((row) => row.codeRunId === currentCodeRunId), [rows, currentCodeRunId]);
  const answersForWholeContext = deferredQuery.trim() !== "" || filter !== "all";
  const canFetch = hasNextPage && !isFetching && !isError;

  useEffect(() => {
    if (canFetch && (answersForWholeContext || !currentLoaded)) onFetchNextPage();
  }, [answersForWholeContext, canFetch, currentLoaded, onFetchNextPage]);

  useEffect(() => { inputRef.current?.focus(); }, []);

  useLayoutEffect(() => {
    if (scrolledToCurrent.current || !currentLoaded) return;
    const list = listRef.current;
    // The row's list item: its height holds while the browser skips the row, and
    // containment makes it the row's offset parent, so positions are read as boxes.
    const item = list?.querySelector<HTMLElement>('[aria-current="true"]')?.parentElement;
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
    const rowsInList = [...(listRef.current?.querySelectorAll<HTMLElement>("[data-code-run-row]") ?? [])];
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
    <Grid columns="implicit" className="code-run-picker" onKeyDown={onKeyDown} ref={rootRef}>
      <Cluster wrap="nowrap" gap="tight" className="code-run-picker-filters">
        <SearchField
          ariaLabel={t("workbench.codeRun.searchPlaceholder")}
          clearAriaLabel={t("workbench.codeRun.searchClear")}
          inputRef={inputRef}
          onChange={(event) => setQuery(event.target.value)}
          onClear={() => setQuery("")}
          placeholder={t("workbench.codeRun.searchPlaceholder")}
          value={query}
        />
        {FILTERS.map((item) => (
          <Button aria-pressed={filter === item.key} className="code-run-picker-filter" key={item.key} onClick={() => setFilter(item.key)} size="sm" variant="ghost">{item.label()}</Button>
        ))}
      </Cluster>
      <ul
        className="code-run-picker-list"
        onScroll={(event) => {
          const list = event.currentTarget;
          if (canFetch && list.scrollHeight - list.scrollTop - list.clientHeight < NEXT_PAGE_SCROLL_MARGIN) onFetchNextPage();
        }}
        ref={listRef}
      >
        {visible.map((row) => <CodeRunPickerRow current={row.codeRunId === currentCodeRunId} key={row.codeRunId} onPick={onPick} row={row} />)}
        {visible.length === 0 && !hasNextPage && !isFetching ? <Row as="li" align="center" gap="normal" className="perdura-text-supporting">{t("workbench.codeRun.noMatch")}</Row> : null}
        {isFetching ? <Row as="li" align="center" gap="normal" className="code-run-picker-status"><LoadingIndicator label={t("workbench.codeRun.listLoading")} /></Row> : null}
        {isError ? <Row as="li" align="center" gap="normal" className="code-run-picker-status"><Text role="supporting" className="is-error">{t("workbench.codeRun.listLoadFailed")}</Text><Button onClick={onFetchNextPage} size="sm" variant="link">{t("personal.retry")}</Button></Row> : null}
      </ul>
    </Grid>
  );
}
