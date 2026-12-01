import { createContext, useContext, type ReactNode } from "react";
import { createPortal } from "react-dom";

/** The header slot a document dialog offers its content for controls that act on that content. */
export const DialogHeaderToolsContext = createContext<HTMLElement | null>(null);

/** Renders its children in the enclosing dialog's header, or in place when there is no such slot. */
export function DialogHeaderTool({ children }: { children: ReactNode }) {
  const slot = useContext(DialogHeaderToolsContext);
  return slot === null ? <>{children}</> : createPortal(children, slot);
}
