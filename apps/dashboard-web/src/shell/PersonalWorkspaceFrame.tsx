import { Grid, Row, Stack, Text } from "@/primitives/StyleUtilities";
import { useEffect, useId, useRef, useState, type CSSProperties, type ReactNode } from "react";
import { List, X } from "@phosphor-icons/react";
import { Button } from "@/primitives/Button";
import { WorkspaceAside } from "./AgentPanel";
import { t } from "@/infra/i18n/t";

/**
 * The sidebar, the page, and the Agent chat docked as a third column beside the
 * page. CSS owns the compact navigation drawer and the chat's bottom sheet.
 */
export function PersonalWorkspaceFrame({ sidebar, title, chatToggle, panel, closePanel, panelWidth, inlineConversation, children, navigationRevision }: {
  navigationRevision: number;
  sidebar: (closeNavigation: ReactNode) => ReactNode;
  title: ReactNode;
  // Shown while the chat column is closed.
  chatToggle: ReactNode;
  panel: ReactNode;
  closePanel?: () => void;
  panelWidth: number;
  inlineConversation: boolean;
  children: ReactNode;
}) {
  const [openedRevision, setOpenedRevision] = useState<number | null>(null);
  const panelOpen = panel !== null && !inlineConversation;
  useEffect(() => { if (panelOpen) setOpenedRevision(null); }, [panelOpen]);
  const sidebarOpen = openedRevision === navigationRevision;
  const sidebarId = useId();
  const navigationToggleRef = useRef<HTMLButtonElement>(null);
  const closeSidebar = () => {
    setOpenedRevision(null);
    if (sidebarOpen) navigationToggleRef.current?.focus();
  };
  const closeNavigation = <Button className="personal-product-navigation-close" aria-label={t("personal.closeNavigation")} variant="icon" onClick={closeSidebar}><X aria-hidden="true" size={18} /></Button>;
  return <Grid columns="implicit" gap="0" className={`personal-product-shell${sidebarOpen ? " is-navigation-open" : ""}`} style={{ "--agent-panel-width": `${panelWidth}px` } as CSSProperties}>
    <aside id={sidebarId} className="personal-product-sidebar" onKeyDown={(event) => { if (event.key === "Escape") closeSidebar(); }}>
      {sidebar(closeNavigation)}
    </aside>
    <Stack gap="0" className="personal-product-main">
      <Button ref={navigationToggleRef} className="personal-product-navigation-toggle" aria-label={t("personal.openNavigation")} aria-expanded={sidebarOpen} aria-controls={sidebarId} variant="icon" onClick={() => setOpenedRevision((value) => value === navigationRevision ? null : navigationRevision)}><List aria-hidden="true" size={19} /></Button>
      {title === null ? null : <Text as="div" role="metadata" className="personal-product-context-location">{title}</Text>}
      {chatToggle}
      <Row className="personal-product-workarea">{inlineConversation ? null : <Stack as="main" gap="0" className="personal-product-content">{children}</Stack>}</Row>
    </Stack>
    <WorkspaceAside inline={inlineConversation} onClose={closePanel}>{panel}</WorkspaceAside>
    {sidebarOpen ? <Button aria-label={t("personal.closeNavigation")} className="personal-product-navigation-scrim" variant="row" onClick={closeSidebar} /> : null}
  </Grid>;
}
