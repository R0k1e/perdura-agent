import { PreviewConversationContext } from "@/primitives/dialog/PreviewConversationContext";
import { useEffect, useRef, useState, type ReactNode } from "react";
import { useWorkspaceNavigation } from "@/app/useWorkspaceNavigation";
import type { ConversationRequest } from "@/app/workspaceShellStore";
import { useWorkspaceShellStore } from "@/app/workspaceShellStore";
import { useWorkspaceStore } from "@/app/workspaceStore";
import type { ContextTarget } from "@/app/contextTarget";
import type { ApiClient } from "@/infra/platform/apiClient";
import { useConnectionApi } from "@/app/useConnectionApi";
import { PersonalSearchRoute } from "@/domains/personal/PersonalSearchRoute";
import { ContextQueryView, SourceUnavailable } from "@/domains/personal/ContextQueryView";
import { AgentStatusLine } from "@/domains/personal/AgentStatusLine";
import { useHeaderAgentStatus } from "@/domains/personal/useHeaderAgentStatus";
import { InlineAgentPresentation } from "@/domains/personal/agentPresentation";
import { useContextHasUnread } from "@/domains/channels/channelQueries";
import { viewWorkspaceTitle, usePersonalContextQuery, useContextDetailQuery, useContextDirectoryQuery, useContextProgressQuery, useContextTitle } from "@/domains/personal/contextQueries";
import { PersonalSidebar, type PersonalDestination } from "@/domains/personal/PersonalSidebar";
import { usePinnedWorkEntries } from "@/domains/personal/usePinnedWorkEntries";
import { useNavigationMarks } from "@/domains/personal/useNavigationMarks";
import { t } from "@/infra/i18n/t";
import { CreateWorkDialog } from "@/domains/personal/CreateWorkDialog";
import { PersonalSpaceCard } from "./PersonalSpaceCard";
import { OverlayStack } from "./OverlayStack";
import { ReceiptTicketHost } from "@/domains/personal/ReceiptHost";
import { PersonalWorkspaceFrame } from "./PersonalWorkspaceFrame";
import { useHomeSwitch } from "./useHomeSwitch";
import { ProductUpdateDialog } from "./ProductUpdateDialog";
import { WorkLocation } from "@/domains/personal/WorkLocation";
import { AgentPanel, AgentPanelToggle, useCompactAgentPanel } from "./AgentPanel";
import { useAgentPanelStore } from "./agentPanelStore";

type ContextKey = Readonly<{ connectionId: string; contextId: string }>;
const sameContext = (left: ContextKey | null, right: ContextKey | null) => left !== null && right !== null && left.connectionId === right.connectionId && left.contextId === right.contextId;

export function PersonalProductShell({ children, conversation }: { children: ReactNode; conversation: (target: ContextTarget, request: ConversationRequest | null) => ReactNode }) {
  const [creatingWork, setCreatingWork] = useState<{ api: ApiClient; connectionId: string } | null>(null);
  const navigationRevision = useWorkspaceStore((state) => state.navigationRevision);
  const searchOpen = useWorkspaceStore((state) => state.searchOpen);
  const center = useWorkspaceStore((state) => state.activeCenterKind);
  const target = useWorkspaceStore((state) => state.selectedContextTarget);
  const focus = useWorkspaceStore((state) => state.contextFocus);
  const { openPersonalPage, openContext, openCenter, openSearch } = useWorkspaceNavigation();
  const shell = useWorkspaceShellStore();
  const pins = usePinnedWorkEntries();
  const panelOpen = useAgentPanelStore((state) => state.open);
  const panelWidth = useAgentPanelStore((state) => state.width);
  const setPanelOpen = useAgentPanelStore((state) => state.setOpen);
  const compact = useCompactAgentPanel();
  const [focusRequest, setFocusRequest] = useState(0);
  // Closing the column by hand hands focus back to the toggle that replaces it.
  const [toggleFocus, setToggleFocus] = useState(false);

  // The page's Agent: a workspace page, its runs or its app address that
  // workspace; every other page addresses the Personal Agent.
  const pageContext: ContextKey | null = (center === "work" || center === "app") && target !== null ? { connectionId: target.connectionId, contextId: target.contextId } : null;
  const pageConnection = useConnectionApi(pageContext?.connectionId ?? null);
  // A Personal conversation intent from another connection follows that connection.
  const [requestedPersonalConnection, setRequestedPersonalConnection] = useState<string | null>(null);
  const personalConnection = useConnectionApi(pageContext?.connectionId ?? requestedPersonalConnection);
  const personalQuery = usePersonalContextQuery(personalConnection.api, personalConnection.connectionId);
  const personalTarget: ContextTarget | null = personalQuery.isSuccess && personalConnection.connectionId !== null ? { connectionId: personalConnection.connectionId, contextId: personalQuery.data.context_id, inferenceId: null } : null;
  const personalTitle = personalQuery.data?.title ?? t("personal.personalAgent");
  const pageKey = pageContext === null ? null : JSON.stringify([pageContext.connectionId, pageContext.contextId]);
  // The Personal switch belongs to the page's Agent it was made on, so a new page's Agent resets it.
  const [switchedOn, setSwitchedOn] = useState<string | null>(null);
  const workspaceTarget: ContextTarget | null = pageContext !== null && !sameContext(pageContext, personalTarget) && (personalQuery.isSuccess || personalQuery.isError) ? { ...pageContext, inferenceId: null } : null;
  const switched = workspaceTarget !== null && switchedOn === pageKey;
  const workspaceDetail = useContextDetailQuery(pageConnection.api, workspaceTarget);
  const contextTitle = useContextTitle();
  // A workspace whose owner cannot open has no detail; its directory row still names it.
  const workspaceTitle = workspaceDetail.data !== undefined || workspaceTarget === null ? viewWorkspaceTitle(workspaceDetail.data) : contextTitle(workspaceTarget.connectionId, workspaceTarget.contextId);

  const homeConnection = useConnectionApi(null);
  const homePersonal = usePersonalContextQuery(homeConnection.api, homeConnection.connectionId);
  const homeDirectory = useContextDirectoryQuery(homeConnection.api, homeConnection.connectionId);
  const directory = useContextDirectoryQuery(personalConnection.api, personalConnection.connectionId);
  const marks = useNavigationMarks(personalConnection.api, personalConnection.connectionId);
  const homeTarget: ContextTarget | null = homePersonal.data !== undefined && homeConnection.connectionId !== null ? { connectionId: homeConnection.connectionId, contextId: homePersonal.data.context_id, inferenceId: null } : null;
  const workspaceAppeared = center === "home" && homeDirectory.data?.items.some(item => item.layer === "workspace") === true;
  const inlineNow = center === "home" && homeTarget !== null && homeDirectory.data !== undefined && !workspaceAppeared;
  const inline = useHomeSwitch(inlineNow, workspaceAppeared, () => {
    if (homeTarget !== null) setRequestedPersonalConnection(homeTarget.connectionId);
    // The conversation stays beside the page; as a sheet it would cover the new workspace rows.
    if (!compact) setPanelOpen(true);
  });
  const panelTarget = inline ? homeTarget : workspaceTarget !== null && !switched ? workspaceTarget : personalTarget;
  const panelApi = inline ? homeConnection.api : workspaceTarget !== null && !switched ? pageConnection.api : personalConnection.api;

  // A conversation intent opens the column on its conversation. The navigation
  // owner already moved the page to a workspace's own conversation; anything
  // else is the Personal Agent beside the page.
  const handledRequest = useRef<ConversationRequest | null>(null);
  useEffect(() => {
    const request = shell.conversationRequest;
    if (request === null || handledRequest.current === request) return;
    handledRequest.current = request;
    const onPage = sameContext(pageContext, request.target);
    setSwitchedOn(onPage ? null : pageKey);
    if (inline && sameContext(homeTarget, request.target)) return;
    if (!onPage) setRequestedPersonalConnection(request.target.connectionId);
    setPanelOpen(true);
    if (request.takeStarterPrompt === undefined) setFocusRequest(value => value + 1);
  }, [shell.conversationRequest, pageKey]);

  const request = shell.conversationRequest !== null && sameContext(panelTarget, shell.conversationRequest.target) ? shell.conversationRequest : null;
  const progress = useContextProgressQuery(panelApi, panelTarget);
  const panelLifecycle = useContextDetailQuery(panelApi, panelTarget).data?.lifecycle;
  const recipientStatus = useHeaderAgentStatus(panelTarget, progress.data, panelLifecycle);
  const unread = useContextHasUnread(panelApi, panelTarget?.connectionId, panelTarget?.contextId);
  const showPanel = inline || panelOpen;
  const closePanel = () => {
    setPanelOpen(false);
    setToggleFocus(true);
  };
  const labels = { search: t("personal.navigation.search"), home: t("personal.navigation.home"), work: t("personal.navigation.work"), settings: t("personal.navigation.settings") };
  const active: PersonalDestination | null = searchOpen ? "search" : center === "home" || center === "settings" || (center === "work" && target === null) ? center : null;
  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === "k") { event.preventDefault(); openSearch(); }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [openSearch]);

  const onWorkspaceAgent = panelTarget !== null && sameContext(panelTarget, workspaceTarget);
  const panel = !showPanel ? null : <AgentPanel inline={inline} title={inline ? homePersonal.data?.title ?? t("personal.personalAgent") : onWorkspaceAgent ? workspaceTitle : personalTitle} label={onWorkspaceAgent ? t("personal.workspaceAgent", { workspace: workspaceTitle }) : undefined} focusRequest={focusRequest}
    status={<AgentStatusLine status={recipientStatus} receivedAt={progress.dataUpdatedAt} />}
    choices={inline || workspaceTarget === null ? null : [
      { key: "personal", label: personalTitle, current: switched, onSelect: () => setSwitchedOn(pageKey) },
      { key: "workspace", label: workspaceTitle, current: !switched, onSelect: () => setSwitchedOn(null) },
    ]}
    onClose={closePanel}>
    {panelTarget === null
      ? panelApi === null ? <SourceUnavailable /> : <ContextQueryView connectionId={personalConnection.connectionId} query={personalQuery}>{() => null}</ContextQueryView>
      : <InlineAgentPresentation key={JSON.stringify([panelTarget.connectionId, panelTarget.contextId])} inline={inline}>{conversation(panelTarget, request)}</InlineAgentPresentation>}
  </AgentPanel>;
  const openPanel = () => { setToggleFocus(false); setPanelOpen(true); setFocusRequest(value => value + 1); };
  return <PreviewConversationContext.Provider value={openPanel}>
    <PersonalWorkspaceFrame navigationRevision={navigationRevision} panel={panel} closePanel={closePanel} panelWidth={panelWidth} inlineConversation={inline}
      chatToggle={showPanel ? null : <div className="agent-panel-toggle-slot"><AgentPanelToggle open={false} unread={unread} autoFocus={toggleFocus} onToggle={openPanel} /></div>}
      sidebar={(closeNavigation) => <PersonalSidebar brand={t("shell.sidebarNav.brandName")} brandAction={closeNavigation}
        marks={marks}
        dailyDestination={center === "receipts" || center === "apps" ? center : center === "app" ? "apps" : null} onOpenResults={() => openCenter("receipts")} onOpenApps={() => openCenter("apps")} active={active} activeTarget={center === "work" ? target : null} labels={labels} pinnedLabel={t("personal.navigation.pinned")} pins={pins} personalContextId={personalTarget?.contextId} entries={directory.data?.items} connectionId={personalConnection.connectionId ?? undefined}
        onNavigate={(destination) => destination === "search" ? openSearch() : destination === "settings" ? openCenter("settings") : openPersonalPage(destination)}
        onOpenWork={(pin, unreadChannel) => unreadChannel === null ? openContext({ ...pin, inferenceId: null }) : openContext({ ...pin, inferenceId: null }, "conversation", { kind: "channel", channelId: unreadChannel.channel_id, firstUnread: true })}
        onCreateWork={personalConnection.api === null || personalConnection.connectionId === null ? undefined : () => {
          if (personalConnection.api !== null && personalConnection.connectionId !== null) setCreatingWork({ api: personalConnection.api, connectionId: personalConnection.connectionId });
        }}
        footer={<PersonalSpaceCard />} />}
      title={center === "work" && target !== null && (target.inferenceId !== null || focus?.kind === "work_item") ? <WorkLocation target={target} focus={focus} label={labels.work} onOpenDirectory={() => openPersonalPage("work")} onNavigate={(next, page) => openContext(next, page)} /> : null}>
      {children}
    </PersonalWorkspaceFrame>

    <PersonalSearchRoute />
    {creatingWork === null ? null : <CreateWorkDialog api={creatingWork.api} connectionId={creatingWork.connectionId} onClose={() => setCreatingWork(null)} onCreated={(created) => openContext(created, "progress")} />}
    <ProductUpdateDialog />
    <ReceiptTicketHost connectionId={personalConnection.connectionId} items={directory.data?.items} />
    <OverlayStack />
  </PreviewConversationContext.Provider>;
}
