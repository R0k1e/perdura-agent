import { createContext } from "react";
import type { DashboardCodeRunRefOutput } from "@/generated/ui/schemas";
import type { ApiClient } from "@/infra/platform/apiClient";
import type { OpenableDashboardLink } from "./messageDashboardLinks";

export type MessageReferenceActions = Readonly<{
  connectionId: string;
  api: ApiClient | null;
  openFile: (origin: DashboardCodeRunRefOutput, path: string, root?: "workspace" | "user" | "agent") => void;
  localFiles?: boolean;
  // Opens a Dashboard link a message writes, on this connection.
  openDashboardLink?: (link: OpenableDashboardLink) => void;
}>;

/** Resolves links in conversation text against the sending Context. */
export const MessageReferenceContext = createContext<MessageReferenceActions | null>(null);
