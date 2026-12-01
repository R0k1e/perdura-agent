import { createContext, useContext, useLayoutEffect, useRef, type RefObject } from "react";

const FOCUSABLE_SELECTOR = 'button:not([disabled]),input:not([disabled]),select:not([disabled]),textarea:not([disabled]),a[href],[tabindex]:not([tabindex="-1"])';
function isVisibleControl(element: HTMLElement) {
  const view = element.ownerDocument.defaultView;
  for (let ancestor: HTMLElement | null = element; ancestor !== null; ancestor = ancestor.parentElement) {
    if (ancestor.hidden || ancestor.inert) return false;
    const style = view?.getComputedStyle(ancestor);
    if (style?.display === "none" || style?.visibility === "hidden" || style?.visibility === "collapse") return false;
  }
  return true;
}
type Boundary = { portals: Map<HTMLElement, () => void>; dismissFrom: (source: HTMLElement) => void };
const boundaries = new WeakMap<Document, Boundary[]>();
const inertLeases = new WeakMap<HTMLElement, { count: number; prior: boolean }>();

function holdInert(element: HTMLElement) {
  const lease = inertLeases.get(element);
  if (lease !== undefined) lease.count += 1;
  else { inertLeases.set(element, { count: 1, prior: element.inert }); element.inert = true; }
  return () => {
    const current = inertLeases.get(element);
    if (current === undefined) return;
    current.count -= 1;
    if (current.count === 0) { element.inert = current.prior; inertLeases.delete(element); }
  };
}
export const ModalFocusBoundaryContext = createContext<Boundary | null>(null);

export function useOwnedModalPortal(element: HTMLElement | null, open: boolean, onDismiss: () => void) {
  const boundary = useContext(ModalFocusBoundaryContext);
  const dismiss = useRef(onDismiss);
  dismiss.current = onDismiss;
  useLayoutEffect(() => {
    if (!open || element === null || boundary === null) return;
    boundary.portals.set(element, () => dismiss.current());
    return () => { boundary.portals.delete(element); };
  }, [boundary, element, open]);
}

export function useModalFocusBoundary({ open, surfaceRef, initialFocusRef, returnFocusRef, host, onClose, getBackgroundElements, modal = true }: {
  // A non-modal surface (a side panel beside the page) leaves the page behind it usable.
  modal?: boolean;
  open: boolean;
  host?: HTMLElement | null;
  surfaceRef: RefObject<HTMLElement | null>;
  initialFocusRef?: RefObject<HTMLElement | null>;
  returnFocusRef?: RefObject<HTMLElement | null>;
  onClose: () => void;
  getBackgroundElements: (surface: HTMLElement) => HTMLElement[];
}) {
  const boundary = useRef<Boundary>({ portals: new Map(), dismissFrom: () => undefined });
  const returnAfterCommit = useRef<HTMLElement | null>(null);
  const options = useRef({ onClose, getBackgroundElements, modal });
  options.current = { onClose, getBackgroundElements, modal };
  useLayoutEffect(() => {
    const surface = surfaceRef.current;
    if (!open || !modal || surface === null) return;
    const release = options.current.getBackgroundElements(surface).map(holdInert);
    return () => release.forEach(item => item());
  }, [open, modal, surfaceRef, host]);
  useLayoutEffect(() => {
    const surface = surfaceRef.current;
    if (!open || surface === null) return;
    const current = boundary.current;
    const document = surface.ownerDocument;
    const stack = boundaries.get(document) ?? [];
    boundaries.set(document, stack);
    stack.push(current);
    const activeElement = document.activeElement;
    const opener = activeElement instanceof HTMLElement && activeElement !== document.body && !surface.contains(activeElement) ? activeElement : null;
    const focusable = () => [surfaceRef.current ?? surface, ...current.portals.keys()].flatMap(root => [...root.querySelectorAll<HTMLElement>(FOCUSABLE_SELECTOR)]).filter(isVisibleControl);
    (initialFocusRef?.current ?? focusable()[0] ?? surface).focus();
    const contains = (target: Node) => (surfaceRef.current ?? surface).contains(target) || [...current.portals.keys()].some(portal => portal.contains(target));
    current.dismissFrom = source => { if (stack.at(-1) === current && contains(source)) options.current.onClose(); };
    const keydown = (event: globalThis.KeyboardEvent) => {
      if (stack.at(-1) !== current || event.defaultPrevented) return;
      if (event.key === "Escape") { event.preventDefault(); event.stopPropagation(); options.current.onClose(); return; }
      if (event.key !== "Tab" || !options.current.modal) return;
      const controls = focusable();
      const first = controls[0], last = controls.at(-1);
      if (first === undefined || last === undefined) { event.preventDefault(); surface.focus(); return; }
      if (event.shiftKey && document.activeElement === first) { event.preventDefault(); last.focus(); }
      else if (!event.shiftKey && document.activeElement === last) { event.preventDefault(); first.focus(); }
    };
    const focusin = (event: FocusEvent) => {
      if (!options.current.modal || stack.at(-1) !== current || !(event.target instanceof Node) || contains(event.target)) return;
      (focusable()[0] ?? surface).focus();
    };
    document.addEventListener("keydown", keydown);
    document.addEventListener("focusin", focusin);
    return () => {
      document.removeEventListener("keydown", keydown);
      document.removeEventListener("focusin", focusin);
      const index = stack.indexOf(current);
      if (index !== -1) stack.splice(index, 1);
      [...current.portals.values()].forEach(dismiss => dismiss());
      const returnTarget = opener?.isConnected ? opener : returnFocusRef?.current;
      returnAfterCommit.current = returnTarget ?? null;
      if (returnTarget?.isConnected && !returnTarget.closest('[inert]')) returnTarget.focus();
    };
  }, [open, surfaceRef, initialFocusRef, returnFocusRef]);
  useLayoutEffect(() => {
    if (!open || surfaceRef.current === null) return;
    const surface = surfaceRef.current;
    if (surface.contains(surface.ownerDocument.activeElement)) return;
    const first = [...surface.querySelectorAll<HTMLElement>(FOCUSABLE_SELECTOR)].find(isVisibleControl);
    (initialFocusRef?.current ?? first ?? surface).focus();
  }, [open, host, surfaceRef, initialFocusRef]);
  useLayoutEffect(() => {
    const target = returnAfterCommit.current;
    returnAfterCommit.current = null;
    // React can restore a retained hidden control after the cleanup phase.
    const surface = surfaceRef.current;
    const document = target?.ownerDocument;
    const active = document?.activeElement;
    const focusWasLost = document !== undefined && (active === document.body || (active instanceof Node && surface?.contains(active)));
    if (!open && focusWasLost && target?.isConnected && isVisibleControl(target)) target.focus();
  });
  return boundary.current;
}
