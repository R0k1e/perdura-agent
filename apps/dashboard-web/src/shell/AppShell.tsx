import { Suspense, useEffect, useRef, useState } from "react";
import { useShallow } from "zustand/react/shallow";
import { hasContextDetailOverlay } from "@/app/contextTarget";
import { resolveProductUpdateDisplay } from "@/app/productUpdateDisplay";
import { resolveBuiltinCenterPage } from "@/app/centerPages";
import { DesktopRuntimeGate } from "@/app/DesktopRuntimeGate";
import { ClientConnectionGate } from "@/app/ClientConnectionGate";
import { NoticeStoreProvider, useNoticeStore } from "@/app/noticeStore";
import { SetupRouteGate } from "@/app/SetupRouteGate";
import { useProductUpdateSummary } from "@/app/useProductUpdateSummary";
import { useWorkspaceShellStore } from "@/app/workspaceShellStore";
import { snapshotFromWorkspace, useWorkspaceNavigation } from "@/app/useWorkspaceNavigation";
import { useWorkspaceStore } from "@/app/workspaceStore";
import { readWorkspaceUrlSnapshot, writeWorkspaceUrl } from "@/app/workspaceUrlState";
import { AgentConversation } from "@/domains/personal/AgentConversation";
import { ContextDetailLayer } from "@/domains/personal/ContextDetailLayer";
import { t } from "@/infra/i18n/t";
import { LoadingIndicator } from "@/primitives/LoadingIndicator";
import { DialogLayer } from "./DialogLayer";
import { NoticeOverlay } from "./NoticeOverlay";
import { LiveConnectionNotice } from "./LiveConnectionNotice";
import { ContextPreviewLayer } from "./OverlayStack";
import { PersonalProductShell } from "./PersonalProductShell";
import { ProductPage } from "./ProductPage";
import { NativeInteractionNotificationConnections } from "@/app/NativeInteractionNotifications";

export function AppShell() {
  return <NoticeStoreProvider><ClientConnectionGate><DesktopRuntimeGate><SetupRouteGate><WorkspaceShell /></SetupRouteGate></DesktopRuntimeGate></ClientConnectionGate></NoticeStoreProvider>;
}

function WorkspaceShell() {
  const { pushNotice } = useNoticeStore();
  const { commitWorkspaceSnapshot, openContext } = useWorkspaceNavigation();
  const snapshot = useWorkspaceStore(useShallow(snapshotFromWorkspace));
  const { setSetupOverlayOpen } = useWorkspaceShellStore();
  const center = snapshot.center === "setup" ? "home" : snapshot.center;
  const page = resolveBuiltinCenterPage(center);
  const Page = page.component;
  const updateNoticeSent = useRef(false);
  const updateQuery = useProductUpdateSummary();
  const [hydrated, setHydrated] = useState(false);
  const showingDetail = snapshot.preview !== null || hasContextDetailOverlay(snapshot.contextTarget, snapshot.contextFocus);

  useEffect(() => {
    const restore = () => {
      const restored = readWorkspaceUrlSnapshot(window.location.search, "home", window.location.hash);
      if (restored.center === "setup") setSetupOverlayOpen(true);
      commitWorkspaceSnapshot({ ...restored, center: restored.center === "setup" ? "home" : restored.center }, "replace");
      setHydrated(true);
    };
    restore();
    window.addEventListener("popstate", restore);
    return () => window.removeEventListener("popstate", restore);
  }, [commitWorkspaceSnapshot, setSetupOverlayOpen]);

  useEffect(() => {
    // Hydration must render its committed store state before this effect writes.
    if (hydrated) writeWorkspaceUrl({ ...snapshot, center }, "replace");
  }, [hydrated, snapshot, center]);

  useEffect(() => { void page.preload(); }, [page]);
  useEffect(() => {
    const display = resolveProductUpdateDisplay(updateQuery.data);
    if (!hydrated || showingDetail || updateNoticeSent.current || display?.startupNotice === null || display === null) return;
    updateNoticeSent.current = true;
    pushNotice(display.startupNotice, "info");
  }, [hydrated, showingDetail, updateQuery.data, pushNotice]);

  return <>
    <NativeInteractionNotificationConnections />
    <PersonalProductShell conversation={(target, request) => <AgentConversation request={request} target={target} onNavigate={openContext} onOpenDashboard={(place) => commitWorkspaceSnapshot(place, "push", place.center === "app")} />}>
      <Suspense fallback={<ProductPage><LoadingIndicator layout="block" size="lg" label={t("app.router.pendingLabel")} /></ProductPage>}><Page /></Suspense>
    </PersonalProductShell>
    {center === "work" && snapshot.contextTarget !== null && snapshot.contextFocus?.kind !== "receipt" ? <ContextDetailLayer target={snapshot.contextTarget} page={snapshot.contextPage} focus={snapshot.contextFocus} onNavigate={openContext} /> : null}
    <ContextPreviewLayer />
    <DialogLayer />
    <NoticeOverlay><LiveConnectionNotice /></NoticeOverlay>
  </>;
}
