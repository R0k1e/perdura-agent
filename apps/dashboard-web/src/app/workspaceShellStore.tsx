import { createContext, useCallback, useContext, useMemo, useRef, useState, type PropsWithChildren } from "react";

import type { ContextFocus, ContextTarget } from "./contextTarget";

export type ConversationRequest = Readonly<{ target: ContextTarget; focus: ContextFocus | null; sequence: number; takeStarterPrompt?: () => string | undefined }>;
export type WorkspaceBackupReceipt = Readonly<{ owner: ContextTarget; title: string | null; connectionLabel: string | null; location: string }>;

type WorkspaceShellStoreValue = {
  backupReceipts: readonly WorkspaceBackupReceipt[];
  retainBackupReceipt: (receipt: WorkspaceBackupReceipt) => void;
  acknowledgeBackupReceipt: (receipt: WorkspaceBackupReceipt) => void;
  conversationRequest: ConversationRequest | null;
  openConversation: (target: ContextTarget, focus: ContextFocus | null, starterPrompt?: string) => void;
  setupOverlayOpen: boolean;
  updateDialogOpen: boolean;
  setSetupOverlayOpen: (open: boolean) => void;
  setUpdateDialogOpen: (open: boolean) => void;
};

const WorkspaceShellStoreContext = createContext<WorkspaceShellStoreValue | null>(null);

export function WorkspaceShellStoreProvider({ children }: PropsWithChildren) {
  const [backupReceipts, setBackupReceipts] = useState<readonly WorkspaceBackupReceipt[]>([]);
  const retainBackupReceipt = useCallback((receipt: WorkspaceBackupReceipt) => {
    setBackupReceipts(current => current.some(item =>
      item.owner.connectionId === receipt.owner.connectionId &&
      item.owner.contextId === receipt.owner.contextId &&
      item.location === receipt.location
    ) ? current : [...current, receipt]);
  }, []);
  const acknowledgeBackupReceipt = useCallback((receipt: WorkspaceBackupReceipt) => {
    setBackupReceipts(current => current.filter(item => item !== receipt));
  }, []);
  const [conversationRequest, setConversationRequest] = useState<ConversationRequest | null>(null);
  const sequence = useRef(0);
  const openConversation = useCallback((target: ContextTarget, focus: ContextFocus | null, starterPrompt?: string) => {
    let pendingPrompt = starterPrompt;
    const takeStarterPrompt = starterPrompt === undefined ? undefined : () => {
      const prompt = pendingPrompt;
      pendingPrompt = undefined;
      return prompt;
    };
    setConversationRequest({ target: { ...target, inferenceId: null }, focus, sequence: ++sequence.current, takeStarterPrompt });
  }, []);
  const [setupOverlayOpen, setSetupOverlayOpen] = useState(false);
  const [updateDialogOpen, setUpdateDialogOpen] = useState(false);
  const value = useMemo(() => ({ backupReceipts, retainBackupReceipt, acknowledgeBackupReceipt, conversationRequest, openConversation, setupOverlayOpen, updateDialogOpen, setSetupOverlayOpen, setUpdateDialogOpen }), [backupReceipts, retainBackupReceipt, acknowledgeBackupReceipt, conversationRequest, openConversation, setupOverlayOpen, updateDialogOpen]);
  return <WorkspaceShellStoreContext.Provider value={value}>{children}</WorkspaceShellStoreContext.Provider>;
}

export function useWorkspaceShellStore(): WorkspaceShellStoreValue {
  const context = useContext(WorkspaceShellStoreContext);
  if (context === null) throw new Error("Workspace shell state requires WorkspaceShellStoreProvider");
  return context;
}
