import { createContext } from "react";

/** The shell's action for returning from a document to its conversation. */
export const PreviewConversationContext = createContext<(() => void) | null>(null);
