import { Stack, Text } from "@/primitives/StyleUtilities";
import { useCallback, useEffect, useLayoutEffect, useRef, useState, useSyncExternalStore, type PointerEvent as ReactPointerEvent, type ReactNode } from "react";
import { CaretDown, Check, SidebarSimple } from "@phosphor-icons/react";
import { AgentPanelActionSlot, type AgentPanelActionEntry } from "@/domains/personal/agentPresentation";
import { t } from "@/infra/i18n/t";
import { Button } from "@/primitives/Button";
import { AnchoredPopover } from "@/primitives/popover/AnchoredPopover";
import { nextTabIndex } from "@/primitives/tabs/keyboard";
import { tooltip } from "@/primitives/tooltip";
import { AGENT_PANEL_DEFAULT_WIDTH, AGENT_PANEL_MAX_WIDTH, AGENT_PANEL_MIN_PAGE_WIDTH, AGENT_PANEL_MIN_WIDTH, useAgentPanelStore } from "./agentPanelStore";

const COMPACT_QUERY = "(max-width: 700px)";
// A sheet dragged below this height closes.
const SHEET_CLOSE_HEIGHT = 140;
const SHEET_MIN_HEIGHT = 180;
const RESIZE_STEP = 16;

function subscribeCompact(notify: () => void) {
  const query = window.matchMedia?.(COMPACT_QUERY);
  query?.addEventListener("change", notify);
  return () => query?.removeEventListener("change", notify);
}

/** At 700px or less the column is a bottom sheet over the page. */
export function useCompactAgentPanel(): boolean {
  return useSyncExternalStore(subscribeCompact, () => window.matchMedia?.(COMPACT_QUERY).matches ?? false, () => false);
}

/** Follows the pointer until it is released, with the pointer captured so an app frame under it never takes it. */
function trackPointer(event: ReactPointerEvent<HTMLElement>, onMove: (event: PointerEvent) => void, onEnd: (event: PointerEvent) => void) {
  event.preventDefault();
  const handle = event.currentTarget;
  const shell = handle.closest<HTMLElement>(".personal-product-shell");
  handle.setPointerCapture(event.pointerId);
  shell?.setAttribute("data-agent-panel-resizing", "");
  const move = (next: PointerEvent) => onMove(next);
  const end = (next: PointerEvent) => {
    handle.removeEventListener("pointermove", move);
    handle.removeEventListener("pointerup", end);
    handle.removeEventListener("pointercancel", end);
    shell?.removeAttribute("data-agent-panel-resizing");
    onEnd(next);
  };
  handle.addEventListener("pointermove", move);
  handle.addEventListener("pointerup", end);
  handle.addEventListener("pointercancel", end);
}

/** The shared dock for the Agent conversation and document previews. */
export function WorkspaceAside({ children, inline, onClose }: { children: ReactNode; inline: boolean; onClose?: () => void }) {
  const compact = useCompactAgentPanel();
  const width = useAgentPanelStore((state) => state.width);
  const setWidth = useAgentPanelStore((state) => state.setWidth);
  const maxWidth = (shell: HTMLElement | null) => {
    const shellBox = shell?.getBoundingClientRect();
    const sidebar = shell?.querySelector(".personal-product-sidebar")?.getBoundingClientRect().width ?? 0;
    return shellBox === undefined ? AGENT_PANEL_MAX_WIDTH : Math.min(AGENT_PANEL_MAX_WIDTH, shellBox.width - sidebar - AGENT_PANEL_MIN_PAGE_WIDTH);
  };
  const resize = (event: ReactPointerEvent<HTMLElement>) => {
    const shell = event.currentTarget.closest<HTMLElement>(".personal-product-shell");
    const panel = event.currentTarget.closest<HTMLElement>(".workspace-aside");
    const right = panel?.getBoundingClientRect().right ?? window.innerWidth;
    const limit = maxWidth(shell);
    const widthAt = (pointer: PointerEvent) => Math.max(AGENT_PANEL_MIN_WIDTH, Math.min(limit, right - pointer.clientX));
    trackPointer(event, (pointer) => setWidth(widthAt(pointer), false), (pointer) => setWidth(widthAt(pointer)));
  };
  const resizeByKey = (key: string, shell: HTMLElement | null) => {
    if (key === "ArrowLeft") setWidth(Math.min(maxWidth(shell), width + RESIZE_STEP));
    else if (key === "ArrowRight") setWidth(width - RESIZE_STEP);
    else if (key === "Home") setWidth(AGENT_PANEL_DEFAULT_WIDTH);
    else return false;
    return true;
  };
  const [sheetHeight, setSheetHeight] = useState<number | null>(null);
  const dragSheet = (event: ReactPointerEvent<HTMLElement>) => {
    const shell = event.currentTarget.closest<HTMLElement>(".personal-product-shell");
    const box = shell?.getBoundingClientRect();
    const bottom = box?.bottom ?? window.innerHeight;
    const tallest = (box?.height ?? window.innerHeight) - 24;
    trackPointer(event, (pointer) => setSheetHeight(Math.max(SHEET_MIN_HEIGHT, Math.min(tallest, bottom - pointer.clientY))), (pointer) => {
      if (bottom - pointer.clientY < SHEET_CLOSE_HEIGHT) { setSheetHeight(null); onClose?.(); }
    });
  };

  return <Stack as="aside" gap="0" className="workspace-aside" role={inline ? "main" : undefined} data-inline={inline} style={!inline && compact && sheetHeight !== null ? { height: `${sheetHeight}px` } : undefined}>
    {inline ? null : compact ? <div className="agent-panel-grab" aria-hidden="true" onPointerDown={dragSheet} /> :
      <div className="agent-panel-resizer" role="separator" aria-orientation="vertical" aria-label={t("personal.resizeAside")} aria-valuemin={AGENT_PANEL_MIN_WIDTH} aria-valuemax={AGENT_PANEL_MAX_WIDTH} aria-valuenow={width} tabIndex={0}
        onPointerDown={resize} onDoubleClick={() => setWidth(AGENT_PANEL_DEFAULT_WIDTH)}
        onKeyDown={(event) => { if (resizeByKey(event.key, event.currentTarget.closest(".personal-product-shell"))) event.preventDefault(); }} />}
    {children}
    <div id="workspace-preview-slot" className="workspace-preview-slot" />
  </Stack>;
}

/** One Agent the panel can talk to on this page. */
export type AgentChoice = Readonly<{ key: string; label: string; current: boolean; onSelect: () => void }>;

/**
 * The Agent chat docked beside the page: a column whose divider resizes it, or
 * a bottom sheet on a narrow screen. The page beside it stays usable.
 */
export function AgentPanel({ title, label, status, choices, onClose, focusRequest, children, inline }: {
  inline: boolean;
  // The current Agent's name as the header shows it.
  title: string;
  // The panel's accessible name, which says it is an Agent.
  label?: string;
  focusRequest: number;
  status: ReactNode;
  // The Agents this page offers, or null where only the Personal Agent applies.
  choices: readonly AgentChoice[] | null;
  onClose: () => void;
  children: ReactNode;
}) {
  const compact = useCompactAgentPanel();
  const surfaceRef = useRef<HTMLElement>(null);
  const [panelAction, setPanelAction] = useState<AgentPanelActionEntry | null>(null);
  // Opening the column by hand, or by a message link, moves focus into it; a remembered open state does not.
  useEffect(() => {
    const surface = surfaceRef.current;
    if (focusRequest > 0 && surface !== null && !surface.contains(document.activeElement)) surface.focus({ preventScroll: true });
  }, [focusRequest]);

  return <Stack gap="0" className="agent-panel">
    <Stack as="section" gap="0" ref={surfaceRef} tabIndex={-1} className="personal-agent-window" aria-label={label ?? title}
      onKeyDown={(event) => { if (event.key === "Escape" && !event.defaultPrevented && compact && !inline && event.target instanceof Node && event.currentTarget.contains(event.target)) { event.preventDefault(); onClose(); } }}>
      <header>
        <div className="personal-agent-heading">{choices === null ? <Text truncate className="personal-agent-title">{title}</Text> : <AgentSelector title={title} choices={choices} />}{status}</div>
        <div className="personal-agent-actions">
          {panelAction?.action}
          {inline ? null : compact
            ? <Button variant="icon" {...tooltip(t("personal.hideChat"))} onClick={onClose}><CaretDown aria-hidden="true" size={16} /></Button>
            : <AgentPanelToggle open unread={false} autoFocus={false} onToggle={onClose} />}
        </div>
      </header>
      <AgentPanelActionSlot.Provider value={setPanelAction}><Stack gap="0" className="personal-agent-conversation">{children}</Stack></AgentPanelActionSlot.Provider>
    </Stack>
  </Stack>;
}

/** The current Agent's name; with a caret, it opens the list of this page's Agents. */
function AgentSelector({ title, choices }: { title: string; choices: readonly AgentChoice[] }) {
  const anchor = useRef<HTMLButtonElement>(null);
  const [open, setOpen] = useState(false);
  // A name that fits needs no tooltip; one cut short shows it whole on hover and focus.
  const [truncated, setTruncated] = useState(false);
  useLayoutEffect(() => {
    const name = anchor.current?.querySelector<HTMLElement>(".personal-agent-title");
    if (name === null || name === undefined) return;
    const measure = () => setTruncated(name.scrollWidth > name.clientWidth);
    measure();
    if (typeof ResizeObserver === "undefined") return;
    const observer = new ResizeObserver(measure);
    observer.observe(name);
    return () => observer.disconnect();
  }, [title]);
  const focusMenu = useCallback((element: HTMLDivElement | null) => {
    if (element !== null) (element.querySelector<HTMLElement>('[aria-checked="true"]') ?? element.querySelector<HTMLElement>("[role=menuitemradio]") ?? element).focus();
  }, []);
  const close = () => { setOpen(false); anchor.current?.focus(); };
  return <>
    <Button ref={anchor} variant="ghost" size="sm" className="personal-agent-selector" aria-haspopup="menu" aria-expanded={open}
      {...(truncated ? { "data-tooltip": title } : {})} onClick={() => setOpen((value) => !value)}>
      <Text truncate className="personal-agent-title">{title}</Text><CaretDown aria-hidden="true" size={12} />
    </Button>
    <AnchoredPopover open={open} anchorRef={anchor} onDismiss={() => setOpen(false)} placement="bottom-start" matchAnchorWidth={false} className="personal-agent-menu" role="menu" aria-label={t("personal.chooseAgent")}>
      <div ref={focusMenu} tabIndex={-1} onKeyDown={(event) => {
        if (event.key === "Escape") { event.preventDefault(); event.stopPropagation(); close(); return; }
        if (event.key === "Tab") { close(); return; }
        const items = [...event.currentTarget.querySelectorAll<HTMLElement>("[role=menuitemradio]")];
        const next = nextTabIndex(event.key, Math.max(0, items.indexOf(document.activeElement as HTMLElement)), items.length, "vertical");
        if (next !== null) { event.preventDefault(); items[next]?.focus(); }
      }}>
        {choices.map((choice) => <Button key={choice.key} role="menuitemradio" aria-checked={choice.current} variant="row" onClick={() => { close(); if (!choice.current) choice.onSelect(); }}>
          <Check aria-hidden="true" size={14} className="personal-agent-menu-mark" /><span>{choice.label}</span>
        </Button>)}
      </div>
    </AnchoredPopover>
  </>;
}

/**
 * Opens and closes the chat column: one control in one place, whether it sits
 * over the page's corner or in the open column's header. The dot marks unread
 * messages in the conversation it would show.
 */
export function AgentPanelToggle({ open, unread, autoFocus, onToggle }: { open: boolean; unread: boolean; autoFocus: boolean; onToggle: () => void }) {
  const label = open ? t("personal.hideChat") : t("personal.chat");
  return <Button className="agent-panel-toggle" variant="icon" {...tooltip(label)} aria-label={unread ? `${label} · ${t("personal.unread")}` : label} aria-expanded={open} autoFocus={autoFocus} onClick={onToggle}>
    <SidebarSimple aria-hidden="true" size={16} mirrored />{unread ? <i className="unread-dot" aria-hidden="true" /> : null}
  </Button>;
}
