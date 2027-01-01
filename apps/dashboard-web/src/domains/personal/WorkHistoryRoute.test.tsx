// @vitest-environment jsdom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { expect, it, vi } from "vitest";
import type { WorkHistorySelection } from "@/app/contextTarget";
import { WorkHistoryRoute } from "./WorkHistoryRoute";
const records = vi.hoisted(() => ({ selection: null as WorkHistorySelection | null, onSelection: null as ((next: WorkHistorySelection) => void) | null }));
vi.mock("./WorkActivityRecords", () => ({ defaultHistory: { filter: "all", range: "all", workItemId: null, eventId: null }, WorkActivityRecords: ({ selection, onSelection }: { selection: WorkHistorySelection; onSelection: (next: WorkHistorySelection) => void }) => { records.selection = selection; records.onSelection = onSelection; return <p>Canonical activity</p>; } }));
vi.mock("@/app/useWorkspaceNavigation", () => ({ useWorkspaceNavigation: () => ({ openContext: vi.fn(), openCenter: vi.fn() }) }));
vi.mock("@/app/useConnectionApi", () => ({ useConnectionApi: () => ({ api: null }) }));
vi.mock("./contextQueries", () => ({ useContextDetailQuery: () => ({ data: undefined }), useContextDirectoryQuery: () => ({ data: undefined }) }));

it("keeps the feed's filters and item scope addressable in the Records page", async () => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  const target = { connectionId: "local", contextId: "research", inferenceId: null };
  const navigate = vi.fn(); const container = document.createElement("div"); const root = createRoot(container);
  const client = new QueryClient();
  await act(async () => root.render(<QueryClientProvider client={client}><WorkHistoryRoute target={target} focus={{ kind: "history", filter: "code_runs", range: "week", workItemId: "review", eventId: null }} onNavigate={navigate} /></QueryClientProvider>));
  expect(records.selection).toMatchObject({ filter: "code_runs", range: "week", workItemId: "review" });
  await act(async () => records.onSelection?.({ filter: "results", range: "today", workItemId: "review", eventId: null }));
  expect(navigate).toHaveBeenLastCalledWith(target, "records", { kind: "history", filter: "results", range: "today", workItemId: "review", eventId: null });
  const parent = container.querySelector<HTMLAnchorElement>(".personal-history-scope a:last-of-type");
  const receipt = JSON.parse(new URL(parent!.href).searchParams.get("item") ?? "null");
  expect(receipt).toEqual({ kind: "receipt", workItemId: "review" });
  await act(async () => root.unmount());
});
