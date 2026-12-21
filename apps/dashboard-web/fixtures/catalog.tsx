import { useState, type ReactNode } from "react";
import { createRoot } from "react-dom/client";
import { Package } from "@phosphor-icons/react";
import { ApiCredentialGate } from "@/app/ApiCredentialGate";
import { AppProviders } from "@/app/providers";
import { WorkPageLoading } from "@/domains/personal/ContextQueryView";
import { BriefingCalendar } from "@/domains/personal/BriefingCalendar";
import { WorkFigures } from "@/domains/personal/ReceiptView";
import { DenseWorkRow, WorkRowLabels } from "@/domains/personal/ReceiptDirectory";
import { PendingDecisionPager } from "@/domains/personal/PendingDecisionPager";
import { PendingDecision } from "@/domains/personal/PendingDecision";
import { ResultsEmptyState } from "@/domains/personal/WorkCollections";
import { WorkPageLayout, type WorkTab } from "@/domains/personal/WorkPageLayout";
import { PluginCatalogToolbar } from "@/domains/plugins/PluginCatalogToolbar";
import { PluginCatalogFiltersControl } from "@/domains/plugins/PluginCatalogFilters";
import type { PluginCatalogFilters } from "@/domains/plugins/PluginsRouteFilterOptions";
import {
  DashboardContextResultView, DashboardWorkActivityResultSubmission,
} from "@/generated/ui/schemas";
import { getLocale, Locale, localeFromTag, setLocale, synchronizeDocumentLocale } from "@/infra/i18n/locale";
import { t } from "@/infra/i18n/t";
import { FailureNote, FailureDetails } from "@/infra/platform/failurePresentation";
import type { ApiClient } from "@/infra/platform/apiClient";
import { ApiError } from "@/infra/platform/apiError";
import { Button } from "@/primitives/Button";
import {
  ErrorState, FeedItem, FeedList, FilterToolbar, LayoutBadge, LayoutCard, LoadingState, PageHeader,
  PageTabs, RowList, SectionHeading, StatStrip,
} from "@/primitives/DashboardLayout";
import { IdentityChip } from "@/primitives/IdentityChip";
import { LoadingIndicator } from "@/primitives/LoadingIndicator";
import { SearchField } from "@/primitives/SearchField";
import { SectionEmptyNote } from "@/primitives/SectionEmptyNote";
import { SettingsRow } from "@/primitives/settingsDisplay";
import { SplitSurface, SplitSurfacePane } from "@/primitives/SplitSurface";
import { Text } from "@/primitives/StyleUtilities";
import { SurfaceEmptyState } from "@/primitives/SurfaceEmptyState";
import { TextField } from "@/primitives/TextField";
import { formatAbsoluteInstant, formatClockInstant } from "@/primitives/timeFormat";
import { hint } from "@/primitives/tooltip";
import { AppShell } from "@/shell/AppShell";
import { PageHead } from "@/shell/PageHead";
import { ProductSectionHeading } from "@/shell/ProductPage";
import { ActivityFeed } from "@/domains/personal/WorkActivityRecords";
import { activityLine } from "@/domains/personal/activityLine";
import { PluginSettingsBrowser } from "@/domains/plugins/PluginSettingsBrowser";
import fixture from "./workspace.json";
import { catalogPendingRequests } from "./transport";
import "@fontsource-variable/inter";
import "@fontsource-variable/geist-mono";
import "@fontsource/young-serif/latin-400.css";
import "@/styles/index.css";
import "./catalog.css";

const params = new URLSearchParams(location.search);
const credentialState = params.get("credential");
setLocale(localeFromTag(params.get("locale")) ?? Locale.ZH_CN);
synchronizeDocumentLocale();

const act = () => {};
const title = "供应商价格比较";
const longTitle = "第四季度三家供应商的含税到货成本、保修条件、配送范围与采购风险核对";
const timestamp = 1794971400;
const datetime = new Date(timestamp * 1000).toISOString();
const open = <Button size="sm" variant="secondary" onClick={act}>打开</Button>;
const stats = <><span>18 项进行中</span><span>3 项成果</span><span>2 项待确认</span><span>1 项异常</span></>;
const sourceLabel = "采购与仓储";
const status = { tone: "attention", word: "待确认", reason: "需要核实付款条款" } as const;
const submission = DashboardContextResultView.parse({
  context_id: "catalog", result_id: "catalog-comparison", title: longTitle, primary_resource_id: null,
  version: 2, source_context_id: "catalog", source_inference_id: null, work_item_id: "comparison",
  resources: [{ resource_id: "comparison-report", name: "供应商报价对比.md", media_type: "text/markdown" }],
  committed_at: timestamp,
});
function ToolbarExample({ shared }: { shared: boolean }) {
  const [searchQuery, onSearchQueryChange] = useState("");
  const [filters, onFiltersChange] = useState<PluginCatalogFilters>({ status: "all" });
  const options = { statuses: [
    { id: "all", label: t("plugins.filters.all"), count: 12 },
    { id: "needs_attention", label: t("plugins.filters.needsAttention"), count: 2 },
    { id: "disabled", label: t("plugins.filters.disabled"), count: 3 },
  ] } as const;
  return shared ? <FilterToolbar label={t("plugins.filters.toolbarAria")} search={
    <SearchField ariaLabel={t("plugins.catalog.searchAria")} clearAriaLabel={t("plugins.catalog.clearSearch")}
      placeholder={t("plugins.catalog.searchPlaceholder")} value={searchQuery}
      onChange={event => onSearchQueryChange(event.target.value)} onClear={() => onSearchQueryChange("")} />
  }><PluginCatalogFiltersControl options={options} filters={filters} onFiltersChange={onFiltersChange} /></FilterToolbar>
    : <PluginCatalogToolbar options={options} filters={filters} onFiltersChange={onFiltersChange}
      searchQuery={searchQuery} onSearchQueryChange={onSearchQueryChange} />;
}

function RequestExample() {
  return <PendingDecisionPager requests={catalogPendingRequests()}>{request =>
    <PendingDecision connectionId="local" contextId={request.context_id} channelId={request.channel_id} messageId={request.message_id} />
  }</PendingDecisionPager>;
}

function WorkRowExample({ overview = false }: { overview?: boolean }) {
  return <div className="receipt-directory-table">
    <WorkRowLabels name={t(overview ? "personal.receiptDirectory.work" : "personal.homeNow.workspaces")} />
    <RowList layout="divided"><DenseWorkRow title={overview ? submission.title : title} phrase={overview ? "已交付" : "等你回答 · 确认验收标准"}
      tone={overview ? "done" : "attention"} elapsed={740} cost={{ value: "$0.08" }}
      messages={3} excerpt="已核对三家供应商的最新报价和配送范围。"
      results={[{ ...submission, unseen: true }]} connectionId="local" onOpen={act} /></RowList>
  </div>;
}

function ReceiptPeriodExample() {
  const today = "2026-10-28";
  const [dates, setDates] = useState({ from: "2026-10-22", through: today });
  return <PageHeader title={t("personal.views.receipts")} actions={<BriefingCalendar value={dates} today={today} onChange={setDates} />}>
    <WorkFigures totals={[
      { key: "time", label: t("personal.receipt.total.activeTime"), value: "12 分 20 秒" },
      { key: "code_runs", label: t("personal.receipt.total.codeRuns"), value: "4" },
      { key: "cost", label: t("personal.receipt.total.cost"), value: "$0.08" },
    ]} />
  </PageHeader>;
}

function CardExample() {
  const description = "比较三家供应商的含税到货成本，整理两周内可交付的采购方案。";
  const preview = <Text tone="normal" truncate className="personal-work-preview"><span className="personal-work-preview-kind">成果</span>{longTitle}</Text>;
  const activity = <Text as="time" role="metadata" className="personal-work-activity" dateTime={datetime}>最近更新 · 09:10</Text>;
  return <LayoutCard recordId="catalog" title={longTitle} description={description} status="进行中" preview={preview}
    statistics={<StatStrip>{stats}</StatStrip>} activity={activity} openLabel="打开工作区" onOpen={act} />;
}

function FeedExample({ shared }: { shared: boolean }) {
  const item = DashboardWorkActivityResultSubmission.parse({
    ...fixture.activity.items.find(entry => entry.kind === "result_submission"), title: longTitle, recorded_at: timestamp,
  });
  if (!shared) return <ActivityFeed items={[item]} connectionId="catalog" onNavigate={act} ownerLabels={new Map([[item.context_id, sourceLabel]])} />;
  const clock = <time dateTime={datetime} {...hint(formatAbsoluteInstant(timestamp))}>{formatClockInstant(timestamp)}</time>;
  const { lead, subject, meta } = activityLine(item);
  return <FeedList showOwners>
    <Text as="li" role="metadata" weight="semibold" className="records-day">{new Date(datetime).toLocaleDateString(getLocale(), { year: "numeric", month: "long", day: "numeric" })}</Text>
    <FeedItem time={clock} owner={sourceLabel} onOpen={act}>{lead} <strong>{subject}</strong><span className="records-row-note">{meta}</span></FeedItem>
  </FeedList>;
}

const tabLabels = { progress: "进展", applications: "应用", records: "记录", triggers: "触发器", files: "文件", settings: "设置" };
const tabOptions = (Object.keys(tabLabels) as WorkTab[]).map(id => ({
  id, label: tabLabels[id],
}));

function TabsExample({ shared }: { shared: boolean }) {
  const [current, setCurrent] = useState<WorkTab>("progress");
  const switchTab = (id: string) => {
    const match = tabOptions.find(tab => tab.id === id);
    if (match !== undefined) setCurrent(match.id);
  };
  return shared ? <PageTabs label="工作区视图" tabs={tabOptions.slice(0, 4)} secondaryTabs={tabOptions.slice(4)}
    current={current} onChange={switchTab} />
    : <WorkPageLayout destination={current} labels={tabLabels} marks={{ applications: true }} navigationLabel="工作区视图" onNavigate={setCurrent}>{null}</WorkPageLayout>;
}

function SplitExample({ shared }: { shared: boolean }) {
  const [detailOpen, setDetailOpen] = useState(false);
  const list = <Button variant="row" aria-current={detailOpen ? "true" : undefined} onClick={() => setDetailOpen(true)}>文件索引插件</Button>;
  const detail = <div><Button variant="link" size="sm" onClick={() => setDetailOpen(false)}>返回列表</Button><p>为采购工作区提供文件索引。</p></div>;
  if (!shared) return <PluginSettingsBrowser scope="instance" detailOpen={detailOpen} list={list} detail={detail} />;
  return <div className="plugins-shell" data-compact-detail-open={detailOpen}>
    {detailOpen ? null : <header className="plugin-settings-header"><SectionHeading title={t("plugins.settings.instanceTitle")} /></header>}
    <SplitSurface className="plugin-rail-detail" compactMode="master-detail" detailOpen={detailOpen}>
      <SplitSurfacePane className="plugin-catalog-pane" kind="rail" label={t("plugins.catalog.listAria")}><div className="plugin-catalog-scroll">{list}</div></SplitSurfacePane>
      <SplitSurfacePane className="plugin-detail-region" kind="detail" label={t("plugins.detail.filteredEmpty")}>{detail}</SplitSurfacePane>
    </SplitSurface>
  </div>;
}

function SystemSplitExample() {
  return <SplitSurface>
    <SplitSurfacePane kind="rail" label="诊断分类"><Button variant="row" aria-current="true">执行诊断</Button></SplitSurfacePane>
    <SplitSurfacePane kind="detail" label="诊断详情"><p>采购比较任务的最近一次运行已完成。</p></SplitSurfacePane>
  </SplitSurface>;
}

function SettingsExample() {
  const [name, setName] = useState(title);
  return <>
    <SettingsRow label="工作区名称"><TextField ariaLabel="工作区名称" value={name} onChange={setName} /></SettingsRow>
    <SettingsRow label="备注"><textarea aria-label="备注" className="field field--area" defaultValue="分别记录三家的保修和付款条款。" /></SettingsRow>
  </>;
}

function EmptyExample({ shared }: { shared: boolean }) {
  const props = { title: "暂无成果", body: "当前工作区没有符合筛选条件的成果。", action: <Button size="sm" variant="secondary" onClick={act}>清除筛选</Button> };
  return <>
    {shared ? <SurfaceEmptyState icon={<Package aria-hidden="true" size={24} />} {...props} /> : <ResultsEmptyState {...props} />}
    <SectionEmptyNote statement="暂无待确认事项。" />
  </>;
}

function ChipsExample({ shared }: { shared: boolean }) {
  return <div className="catalog-inline">
    {shared ? <LayoutBadge>已归档</LayoutBadge> : <span className="chip chip--soft">已归档</span>}
    {shared ? <LayoutBadge tone="waiting">待确认</LayoutBadge> : <span className="chip is-wait">待确认</span>}
    <IdentityChip value="submission-comparison-2026-11-18" />
  </div>;
}

function Pair({ title, source, original, shared }: { title: string; source: string; original: ReactNode; shared: ReactNode }) {
  return <section className="catalog-pair">
    <h2>{title}</h2>
    <div className="catalog-columns">
      <div className="catalog-sample"><h3>现有实现 · {source}</h3><div className="catalog-specimen">{original}</div></div>
      <div className="catalog-sample"><h3>共享组件</h3><div className="catalog-specimen">{shared}</div></div>
    </div>
  </section>;
}

function Specimen({ title, children }: { title: string; children: ReactNode }) {
  return <section className="catalog-pair catalog-product">
    <h2>{title}</h2><div className="catalog-specimen">{children}</div>
  </section>;
}

function LayoutCatalog() {
  const [theme, setTheme] = useState(() => new URLSearchParams(location.search).get("theme") === "dark" ? "dark" : "light");
  const statement = "无法读取工作区成果。";
  const context = "正在显示上次保存的成果。";
  const retry = <Button variant="secondary" size="sm" onClick={act}>重试</Button>;
  const evidence = <FailureDetails evidence="fixture: results read unavailable" />;
  return <main className="catalog" data-catalog-theme={theme}>
    <div className="catalog-title"><h1>Perdura 布局组件对照</h1>
      <Button size="sm" variant="secondary" aria-pressed={theme === "dark"} onClick={() => setTheme(current => current === "light" ? "dark" : "light")}>深色预览</Button>
    </div>
    <Pair title="页面标题" source="工作区与全局成果"
      original={<PageHead title={title} status={status} meta={[sourceLabel, "更新于 09:10"]} actions={open} />}
      shared={<PageHeader title={title} status={status} metadata={[sourceLabel, "更新于 09:10"]} actions={open} />} />
    <Pair title="工具栏" source="插件目录" original={<ToolbarExample shared={false} />} shared={<ToolbarExample shared />} />
    <Pair title="章节标题" source="工作区成果"
      original={<ProductSectionHeading title="近期成果" metadata="3 项" actions={open} />}
      shared={<SectionHeading title="近期成果" metadata="3 项" actions={open} />} />
    <Specimen title="首页 · 工作区与待确认决定">
      <div className="open-request-list"><RequestExample /></div>
      <WorkRowExample />
    </Specimen>
    <Specimen title="回执 · 日期范围">
      <ReceiptPeriodExample />
      <a className="receipt-link" href={`?center=receipts&fixture=receipts-empty&theme=${theme}&locale=${getLocale()}`}>{t("personal.receiptDirectory.emptyStates.instance.title")}</a>
    </Specimen>
    <Specimen title="工作区概览 · 长名称与交付"><WorkRowExample overview /></Specimen>
    <Pair title="工作区卡片与统计" source="工作区目录" original={<CardExample />} shared={<CardExample />} />
    <Pair title="统计条" source="工作区目录" original={<StatStrip>{stats}</StatStrip>} shared={<StatStrip>{stats}</StatStrip>} />
    <Pair title="列表与详情" source="插件设置"
      original={<SplitExample shared={false} />} shared={<SplitExample shared />} />
    <Pair title="双栏与纵向堆叠" source="系统诊断"
      original={<SystemSplitExample />} shared={<SystemSplitExample />} />
    <Pair title="活动条目" source="活动记录" original={<FeedExample shared={false} />} shared={<FeedExample shared />} />
    <Pair title="空状态" source="成果与工作区概览" original={<EmptyExample shared={false} />} shared={<EmptyExample shared />} />
    <Pair title="加载状态" source="工作区页面与路由"
      original={<><WorkPageLoading title="成果" /><LoadingIndicator label="正在加载" layout="block" size="lg" /></>}
      shared={<><LoadingState title="成果" label={t("personal.loadingWorkPage", { page: "成果" })} /><LoadingIndicator label="正在加载" layout="block" size="lg" /></>} />
    <Pair title="错误状态" source="工作区读取失败"
      original={<FailureNote className="failure-note--scoped" failure={statement}><p className="failure-note__context">{context}</p><div className="failure-note__action">{retry}</div>{evidence}</FailureNote>}
      shared={<ErrorState statement={statement} context={context} action={retry} evidence={evidence} />} />
    <Pair title="表单布局" source="设置" original={<SettingsExample />} shared={<SettingsExample />} />
    <Pair title="标签页" source="工作区导航" original={<TabsExample shared={false} />} shared={<TabsExample shared />} />
    <Pair title="徽标与标识" source="胶囊样式与标识控件" original={<ChipsExample shared={false} />} shared={<ChipsExample shared />} />
  </main>;
}

function CredentialExample({ state }: { state: string }) {
  const [api] = useState<ApiClient>(() => ({
    rootUrl: () => location.origin,
    url: path => new URL(path, location.origin).href,
    fetch: async () => {
      if (state === "pairing") {
        return Response.json({ pairing_id: "fixture-pairing", display_code: "1234", expires_in_seconds: 300, status: "pending" });
      }
      throw new ApiError(state === "reconnect" ? 503 : 401, { kind: "unparsable", body: "" });
    },
  }));
  return <ApiCredentialGate api={api} mode="web-browser" enabled />;
}

const root = document.getElementById("root");
if (root === null) throw new Error("Catalog root is missing");
const emptyReceipts = params.get("fixture") === "receipts-empty";
if (emptyReceipts) document.documentElement.dataset.fixtureTheme = params.get("theme") === "dark" ? "dark" : "light";
const credentialExample = credentialState !== null ? <CredentialExample state={credentialState} /> : null;
createRoot(root).render(<AppProviders>{credentialExample ?? (emptyReceipts ? <AppShell /> : <LayoutCatalog />)}</AppProviders>);
