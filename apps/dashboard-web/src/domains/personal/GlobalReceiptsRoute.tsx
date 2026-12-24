import { useState, type MouseEvent } from "react";
import { useQueries, useQuery } from "@tanstack/react-query";
import { dashboardReceiptsPeriod } from "@/generated/ui/client";
import type { DashboardInferenceSummaryViewOutput } from "@/generated/ui/schemas";
import { requireApiClient } from "@/infra/platform/apiClient";
import { queryKeys } from "@/infra/query/keys";
import { useWorkspaceStore } from "@/app/workspaceStore";
import { buildWorkspaceSearch } from "@/app/workspaceUrlState";
import type { ContextFocus } from "@/app/contextTarget";
import { getLocale } from "@/infra/i18n/locale";
import { LoadingIndicator } from "@/primitives/LoadingIndicator";
import { shiftCivilDate, zonedMidnight } from "@/primitives/timeFormat";
import { PageHeader } from "@/primitives/DashboardLayout";
import { CheckboxControl } from "@/primitives/CheckboxControl";
import { Select } from "@/primitives/Select";
import { Grid, Inline } from "@/primitives/StyleUtilities";
import { ProductPage } from "@/shell/ProductPage";
import { useConnectionApi } from "@/app/useConnectionApi";
import { useWorkspaceNavigation } from "@/app/useWorkspaceNavigation";
import { t } from "@/infra/i18n/t";
import { AvailabilityNotice, SourceUnavailable } from "./ContextQueryView";
import { useContextDirectoryQuery, usePersonalContextQuery, viewWorkspaceTitle } from "./contextQueries";
import { workspaceReceiptOptions } from "./useReceipt";
import { listEntries, WorkList, type WorkListOrder } from "./ReceiptDirectory";
import { BriefingCalendar, briefingDate } from "./BriefingCalendar";
import { briefingWindow } from "./activityQueries";
import { WorkFigures } from "./ReceiptView";
import { summaryCost } from "./receiptModel";
import { formatSpanTotal } from "@/primitives/span";

export function GlobalReceiptsRoute() {
  const { api, connectionId } = useConnectionApi(null);
  const directory = useContextDirectoryQuery(api, connectionId);
  const personal = usePersonalContextQuery(api, connectionId);
  const { openContext, openCenter } = useWorkspaceNavigation();
  const dateSelection = useWorkspaceStore(state => state.receiptDates);
  const today = briefingDate(Date.now() / 1000);
  const dates = dateSelection === "all" ? null : dateSelection ?? { from: today, through: today };
  const window = dates === null ? { since: 0, until: briefingWindow(today).until } : briefingWindow(dates.from, dates.through);
  const [firstCalendarDay, setFirstCalendarDay] = useState<string | null>(null);
  const dayStarts = firstCalendarDay === null ? [] : Array.from({ length: 43 }, (_, index) => zonedMidnight(shiftCivilDate(firstCalendarDay, index))).filter(at => at >= 0);
  const periodKey = queryKeys.receiptPeriod(connectionId);
  const period = useQuery({
    queryKey: [...periodKey, window],
    queryFn: ({ signal }) => dashboardReceiptsPeriod(window, { signal }, requireApiClient(api, "Receipts period").fetch),
    enabled: api !== null && connectionId !== null,
  });
  const calendar = useQuery({
    queryKey: [...periodKey, "calendar", dayStarts[0], dayStarts.at(-1)],
    queryFn: ({ signal }) => dashboardReceiptsPeriod({ since: dayStarts[0], until: dayStarts.at(-1) ?? dayStarts[0], day_starts: dayStarts }, { signal }, requireApiClient(api, "Receipts calendar").fetch),
    enabled: api !== null && connectionId !== null && dayStarts.length > 1,
  });
  const recordedDays = new Set(calendar.data?.recorded_days?.map(at => briefingDate(at)));
  const [contextId, setContextId] = useState<string | null>(null);
  const [includeArchived, setIncludeArchived] = useState(true);
  const [order, setOrder] = useState<Exclude<WorkListOrder, "attention">>("workspace");
  // The period's figures count every Context, Personal too, though the workspace directory
  // never lists Personal. Its own work is listed first, under its own name; it has no children.
  const workspaces = directory.data?.items ?? [];
  // A failed job is listed in a period only when it stopped inside it, so an earlier period can still be empty.
  const failedInPeriod = (run: DashboardInferenceSummaryViewOutput | null | undefined) => {
    const at = run == null ? null : run.settled_at ?? run.admitted_at;
    return at != null && (dates === null || (at >= window.since && at < window.until)) ? run : null;
  };
  const owners = [
    ...(personal.data === undefined ? [] : [{ id: personal.data.context_id, title: personal.data.title ?? t("personal.personalAgent"), closed: false, available: true, contextIds: [personal.data.context_id], failed: null }]),
    ...workspaces.map(item => ({
      id: item.context_id, title: viewWorkspaceTitle(item), closed: item.lifecycle === "closed", available: item.availability === "available",
      contextIds: [item.context_id, ...(item.descendant_context_ids ?? [])],
      failed: (item.failed_inference_count ?? 0) > 0 ? failedInPeriod(item.latest_inference) : null,
    })),
  ];
  const visibleOwners = owners.filter(owner => includeArchived || !owner.closed);
  const selected = visibleOwners.filter(owner => contextId === null || owner.id === contextId);
  const workspaceOptions = [{ value: "all", label: t("personal.allWork") }, ...visibleOwners.map(owner => ({ value: owner.id, label: owner.title }))];
  const sources = owners.filter(owner => owner.available).flatMap(owner => owner.contextIds.map(id => ({ id, group: { id: owner.id, title: owner.title }, failed: id === owner.id ? owner.failed : null })));
  const receiptQuery = (id: string, bounds?: { since: number; until: number; include_open: boolean }) =>
    workspaceReceiptOptions(api, connectionId === null ? null : { connectionId, contextId: id, inferenceId: null }, bounds);
  const bounds = dates === null ? undefined : { ...window, include_open: false };
  const receipts = useQueries({ queries: sources.map(source => receiptQuery(source.id, bounds)) });
  const periodItems = receipts.flatMap((read, index) => read.data === undefined ? [] : listEntries(read.data, sources[index].group, sources[index].failed));
  const periodLoading = directory.isPending || personal.isPending || receipts.some(read => read.isPending);
  const checkAllDates = dates !== null && !periodLoading && periodItems.length === 0;
  const allDatesReceipts = useQueries({ queries: checkAllDates ? sources.map(source => receiptQuery(source.id)) : [] });
  const hasWorkOutsidePeriod = allDatesReceipts.some(read => read.data !== undefined && listEntries(read.data).length > 0);
  const loading = periodLoading || (!hasWorkOutsidePeriod && allDatesReceipts.some(read => read.isPending));
  if (api === null || connectionId === null) return <ProductPage><PageHeader title={t("personal.views.receipts")} /><SourceUnavailable /></ProductPage>;

  const selectedIds = new Set(selected.map(owner => owner.id));
  const items = periodItems.filter(item => item.workspace !== undefined && selectedIds.has(item.workspace.id));
  const failures = [directory, personal, period, ...receipts, ...allDatesReceipts].filter(read => read.isError).map(read => ({
    failure: read.error, onRetry: () => { void read.refetch(); }, retrying: read.isFetching,
  }));
  const overview = period.data;
  const countFormat = new Intl.NumberFormat(getLocale());
  const activityLink = (filter: "replies" | "decisions") => {
    const focus: ContextFocus = { kind: "history", filter, range: "all", dates, workItemId: null, eventId: null, global: true, presentation: "full" };
    const href = buildWorkspaceSearch({ center: "history", contextTarget: null, contextPage: "progress", contextFocus: focus, searchQuery: "", settingsSection: null, pluginTarget: null });
    return { href, onClick: (event: MouseEvent<HTMLAnchorElement>) => {
      if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
      event.preventDefault();
      openCenter("history", "push", { contextFocus: focus });
    } };
  };
  const showAllDates = () => openCenter("receipts", "push", { receiptDates: "all" });
  const unavailable = workspaces.filter(item => item.availability === "unavailable");
  const absenceKnown = failures.length === 0 && unavailable.length === 0 && overview?.incomplete !== true;
  const empty = periodItems.length > 0 ? "filtered" : hasWorkOutsidePeriod ? "period" : absenceKnown ? "instance" : null;
  return <ProductPage className="personal-global-results">
    <PageHeader title={t("personal.views.receipts")} actions={<BriefingCalendar value={dates} today={today} presetLabels recordedDays={recordedDays} onVisibleDays={setFirstCalendarDay}
      onChange={receiptDates => openCenter("receipts", "push", { receiptDates })} onClear={showAllDates} />}>
      {period.isPending ? <LoadingIndicator label={t("app.router.pendingLabel")} /> : null}
      {overview === undefined ? null : <WorkFigures layout="period" totals={[
        { key: "time", label: t("personal.receipt.total.activeTime"), value: formatSpanTotal(overview.active_seconds) },
        { key: "code_runs", label: t("personal.receipt.total.codeRuns"), value: countFormat.format(overview.code_run_count) },
        { key: "cost", label: t("personal.receipt.total.cost"), ...summaryCost(overview) },
        { key: "received", label: t("personal.receiptPeriod.received"), value: countFormat.format(overview.received_count), link: activityLink("replies") },
        { key: "answered", label: t("personal.receiptPeriod.answered"), value: countFormat.format(overview.answered_count), link: activityLink("decisions") },
      ]} />}
    </PageHeader>
    <Grid columns="implicit" gap="loose" className="product-section-body">
      <AvailabilityNotice connectionId={connectionId} failures={failures} unavailable={overview?.incomplete ?? false} sources={unavailable} />
      <WorkList items={items} loading={loading} connectionId={connectionId} onNavigate={openContext} order={order}
        empty={{ kind: empty, onHome: () => openCenter("home"), onAllDates: showAllDates, onClearFilters: () => {
          setContextId(null);
          setIncludeArchived(true);
        } }} filterEnd={<Inline as="label" align="center" gap="normal" className="perdura-text-metadata results-archived"><CheckboxControl checked={includeArchived} onChange={event => {
          const checked = event.target.checked;
          setIncludeArchived(checked);
          if (!checked && selected.some(owner => owner.id === contextId && owner.closed)) setContextId(null);
        }} /><span>{t("personal.resultsPage.includeArchived")}</span></Inline>}>
        <div className="receipt-workspace-select"><Select ariaLabel={t("personal.resultWorkFilter")} value={contextId ?? "all"} options={workspaceOptions}
          placeholder={t("personal.resultWorkFilter")} emptyOptionsMessage={t("personal.unavailable")}
          onChange={value => setContextId(value === "all" ? null : value)} /></div>
        <Select ariaLabel={t("personal.receiptDirectory.order")} value={order}
          options={[{ value: "workspace", label: t("personal.receiptDirectory.byWorkspace") }, { value: "recent", label: t("personal.receiptDirectory.byRecency") }]}
          placeholder={t("personal.receiptDirectory.order")} emptyOptionsMessage={t("personal.unavailable")} onChange={setOrder} />
      </WorkList>
    </Grid>
  </ProductPage>;
}
