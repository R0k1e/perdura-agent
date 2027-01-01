import { Cluster, Grid, Stack, Text } from "@/primitives/StyleUtilities";
import { ProductBrand } from "@/primitives/ProductWordmark";
import { useContextTitle } from "./contextQueries";
import type { ReactNode } from "react";
import { House, WarningCircle, Plus, MagnifyingGlass, CaretRight, Clock, Receipt, Browsers } from "@phosphor-icons/react";
import { SidebarGroupLabel, SidebarRow } from "@/shell/SidebarRow";
import { StatusDot, type StatusTone } from "@/primitives/StatusDot";
import type { DashboardContextDirectoryItemViewOutput, DashboardUnreadLocationViewOutput } from "@/generated/ui/schemas";
import { presentedDirectoryStatus, presentedStatusTone } from "./AgentStatusLine";
import { WorkspaceActionMenu } from "./WorkspaceActionMenu";
import type { ContextTarget } from "@/app/contextTarget";
import { Button } from "@/primitives/Button";
import { t } from "@/infra/i18n/t";
import { tooltip } from "@/primitives/tooltip";
import type { NavigationMarks } from "./useNavigationMarks";

export type PersonalDestination = "search" | "home" | "work" | "settings";
type PinnedTarget = Pick<ContextTarget, "connectionId" | "contextId">;
/** Opens a workspace; `unread` is where its first unread message is, when it has one. */
export type OpenWork = (target: PinnedTarget, unread: DashboardUnreadLocationViewOutput | null) => void;
export type PinnedWorkEntry = Readonly<PinnedTarget & { title: string; tone?: StatusTone; statusLabel?: string; unavailable?: boolean; observedTitle?: string | null }>;

function isCurrentTarget(activeTarget: PinnedTarget | null, target: PinnedTarget) {
  return activeTarget?.connectionId === target.connectionId && activeTarget.contextId === target.contextId;
}

export function PersonalSidebar({ brand, brandAction, active, activeTarget, labels, pinnedLabel, pins, entries = [], connectionId, personalContextId, onNavigate, onOpenWork, footer, dailyDestination, marks, onOpenResults, onOpenApps, onCreateWork }: {
  brand: string;
  brandAction: ReactNode;
  active: PersonalDestination | null;
  activeTarget: PinnedTarget | null;
  labels: Readonly<Record<PersonalDestination, string>>;
  pinnedLabel: string;
  pins: readonly PinnedWorkEntry[];
  onNavigate: (destination: PersonalDestination) => void;
  onOpenWork: OpenWork;
  footer: ReactNode;
  marks?: NavigationMarks;
  dailyDestination?: "receipts" | "apps" | null;
  onCreateWork?: () => void;
  onOpenResults?: () => void;
  onOpenApps?: () => void;
  entries?: readonly DashboardContextDirectoryItemViewOutput[];
  connectionId?: string;
  personalContextId?: string;
}) {
  const destinations = [
    { id: "search", Icon: MagnifyingGlass },
    { id: "home", Icon: House },
  ] as const;
  return <Stack gap="0" className="personal-sidebar">
    <Cluster as="header" wrap="nowrap" className="personal-sidebar-brand">
      <ProductBrand />
      {brandAction}
    </Cluster>
    <Stack as="nav" gap="0" className="personal-sidebar-navigation" aria-label={brand}>
      <Grid columns="single" gap="tight">
        {destinations.map(({ id, Icon }) => <SidebarRow key={id} label={<MarkedLabel text={labels[id]} marked={id === "home" && marks?.home === true} />} description={id === "home" && marks?.home === true ? t("personal.hasNew") : undefined} active={active === id} marker={<Icon size={16} aria-hidden="true" />} onActivate={() => onNavigate(id)} />)}
        <SidebarRow label={<MarkedLabel text={t("personal.views.receipts")} marked={marks?.results === true} />} description={marks?.results === true ? t("personal.hasNew") : undefined} active={dailyDestination === "receipts"} marker={<Receipt size={16} aria-hidden="true" />} onActivate={onOpenResults} /><SidebarRow label={<MarkedLabel text={t("personal.apps.title")} marked={marks?.apps === true} />} description={marks?.apps === true ? t("personal.hasNew") : undefined} active={dailyDestination === "apps"} marker={<Browsers size={16} aria-hidden="true" />} onActivate={onOpenApps} />
      </Grid>
      {pins.length === 0 ? null : <PinnedWork entries={entries} connectionId={connectionId} label={pinnedLabel} pins={pins} activeTarget={activeTarget} onOpenWork={onOpenWork} />}
      {connectionId === undefined ? null : <section className="personal-sidebar-pins">
        <Cluster wrap="nowrap" gap="tight" className="personal-workspace-heading">
          <Button variant="row" className="personal-workspace-overview" {...tooltip(t("personal.workspaces"))} aria-current={active === "work" && activeTarget === null ? "page" : undefined} onClick={() => onNavigate("work")}><span>{t("personal.workspaces")}</span><CaretRight size={14} aria-hidden="true" /></Button>
          {onCreateWork === undefined ? null : <Button variant="icon" className="personal-workspace-create" {...tooltip(t("personal.createWork"))} onClick={onCreateWork}><Plus size={18} aria-hidden="true" /></Button>}
        </Cluster>
        {entries.filter(item => item.context_id !== personalContextId && item.lifecycle !== "closed" && !pins.some(pin => pin.connectionId === connectionId && pin.contextId === item.context_id)).map(item => <WorkspaceSidebarRow key={item.context_id} item={item} connectionId={connectionId} activeTarget={activeTarget} onOpenWork={onOpenWork} />)}
      </section>}
    </Stack>
    <Cluster as="footer" wrap="nowrap" gap="0" className="personal-sidebar-footer">{footer}</Cluster>
  </Stack>;
}

function PinnedWork({ label, pins, activeTarget, onOpenWork, entries, connectionId }: { connectionId?: string; entries: readonly DashboardContextDirectoryItemViewOutput[]; label: string; pins: readonly PinnedWorkEntry[]; activeTarget: PinnedTarget | null; onOpenWork: OpenWork }) {
  const contextTitle = useContextTitle();
  return <section className="personal-sidebar-pins"><SidebarGroupLabel secondaryAction={<span>{pins.length}</span>}>{label}</SidebarGroupLabel>
    {pins.map(pin => {
      const item = pin.connectionId === connectionId ? entries.find(item => item.context_id === pin.contextId) : undefined;
      const unavailable = pin.unavailable === true || item?.availability === "unavailable";
      const name = contextTitle(pin.connectionId, pin.contextId, unavailable ? item?.title ?? pin.observedTitle ?? undefined : pin.title);
      return <PinnedWorkRow key={JSON.stringify([pin.connectionId, pin.contextId])} pin={pin} name={name} unavailable={unavailable} lifecycle={item?.lifecycle ?? "unavailable"} title={item?.title} unread={unavailable ? null : unreadLocation(item)} activeTarget={activeTarget} onOpenWork={onOpenWork} />;
    })}
  </section>;
}

function PinnedWorkRow({ pin, name, unavailable, lifecycle, title, unread, activeTarget, onOpenWork }: { pin: PinnedWorkEntry; name: string; unavailable: boolean; lifecycle: NonNullable<DashboardContextDirectoryItemViewOutput["lifecycle"]> | "unavailable"; title: string | null | undefined; unread: DashboardUnreadLocationViewOutput | null; activeTarget: PinnedTarget | null; onOpenWork: OpenWork }) {
  return <WorkspaceActionMenu target={{ ...pin, inferenceId: null }} lifecycle={lifecycle} title={title}><SidebarRow active={isCurrentTarget(activeTarget, pin)} label={<WorkspaceLabel name={name} unavailable={unavailable} unread={unread !== null} />} rowTitle={withUnread(pin.statusLabel === undefined ? name : `${name} · ${pin.statusLabel}`, unread !== null)} marker={unavailable ? <WarningCircle size={17} aria-hidden="true" /> : <span role={pin.statusLabel === undefined ? undefined : "img"} aria-label={pin.statusLabel}><StatusDot tone={pin.tone ?? "neutral"} /></span>} onActivate={() => onOpenWork({ connectionId: pin.connectionId, contextId: pin.contextId }, unread)} /></WorkspaceActionMenu>;
}

/** A navigation row's name with the unread dot when it holds something new. */
function MarkedLabel({ text, marked }: { text: string; marked: boolean }) {
  return <Grid as="span" columns="implicit" className="personal-navigation-label"><span>{text}</span>{marked ? <i className="unread-dot" aria-hidden="true" /> : null}</Grid>;
}

function WorkspaceLabel({ name, unavailable, unread = false }: { name: string; unavailable: boolean; unread?: boolean }) {
  return <Grid as="span" columns="implicit" className="personal-workspace-label"><span className="personal-workspace-name">{name}</span>{unavailable ? <Text role="supporting" className="personal-workspace-unavailable">{t("personal.agentStatus.unavailable")}</Text> : null}{unread ? <i className="unread-dot" aria-hidden="true" /> : null}</Grid>;
}

/** Where a workspace's first unread message is, from its directory entry; an unavailable one states none. */
function unreadLocation(item: DashboardContextDirectoryItemViewOutput | undefined): DashboardUnreadLocationViewOutput | null {
  return item?.availability === "available" && (item.unread_count ?? 0) > 0 ? item.first_unread ?? null : null;
}

function withUnread(rowTitle: string, unread: boolean): string {
  return unread ? `${rowTitle} · ${t("personal.unread")}` : rowTitle;
}

function WorkspaceSidebarRow({ item, connectionId, activeTarget, onOpenWork }: { activeTarget: PinnedTarget | null; item: DashboardContextDirectoryItemViewOutput; connectionId: string; onOpenWork: OpenWork }) {
  const contextTitle = useContextTitle();
  const target = { connectionId, contextId: item.context_id, inferenceId: null };
  const unavailable = item.availability !== "available";
  const name = contextTitle(connectionId, item.context_id, unavailable ? item.title ?? undefined : item.title);
  const status = presentedDirectoryStatus(item);
  const unread = unreadLocation(item);
  return <WorkspaceActionMenu target={target} lifecycle={item.lifecycle ?? "unavailable"} title={item.title}>
    <SidebarRow active={isCurrentTarget(activeTarget, target)} rowTitle={withUnread(`${name} · ${unavailable ? t("personal.agentStatus.unavailable") : status.label}`, unread !== null)} label={<WorkspaceLabel name={name} unavailable={unavailable} unread={unread !== null} />} marker={unavailable ? <WarningCircle size={17} aria-hidden="true" /> : (status.state === "idle" || status.state === "waiting") && item.next_timer_fire_at != null ? <Clock className="personal-sidebar-timer" size={16} aria-label={t("personal.timerDriven")} /> : <StatusDot tone={presentedStatusTone(status.state)} />} onActivate={() => onOpenWork(target, unread)} />
  </WorkspaceActionMenu>;
}
