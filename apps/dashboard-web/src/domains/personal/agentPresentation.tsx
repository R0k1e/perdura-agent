import { createContext, useContext, useEffect, useState, type Dispatch, type ReactNode, type SetStateAction } from "react";

const InlinePresentation = createContext(false);

/** Before a workspace exists, the Personal conversation is the page. */
export function InlineAgentPresentation({ inline, children }: { inline: boolean; children: ReactNode }) {
  return <InlinePresentation.Provider value={inline}>{children}</InlinePresentation.Provider>;
}

export function useInlineAgentPresentation() { return useContext(InlinePresentation); }

export type AgentPanelActionEntry = Readonly<{ owner: object; action: ReactNode }>;

export const AgentPanelActionSlot = createContext<Dispatch<SetStateAction<AgentPanelActionEntry | null>> | null>(null);

/**
 * Places `children` among the chat column's header actions. The conversation
 * on display contributes it and withdraws it when it unmounts or React
 * Activity hides it.
 */
export function AgentPanelAction({ children }: { children: ReactNode }) {
  const publish = useContext(AgentPanelActionSlot);
  const [owner] = useState(() => ({}));
  useEffect(() => {
    if (publish === null) return;
    publish({ owner, action: children });
    return () => publish((current) => current?.owner === owner ? null : current);
  }, [publish, owner, children]);
  return null;
}
