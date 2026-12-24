// @vitest-environment jsdom
import { untilObserved } from "@/__tests__/observedUpdate";
import { createDashboardTestFetch } from "@/__tests__/dashboardTestFetch";
import { act } from "react";
import { createRoot } from "react-dom/client";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { WorkspaceShellStoreProvider } from "@/app/workspaceShellStore";
import { NoticeStoreProvider } from "@/app/noticeStore";
import { t } from "@/infra/i18n/t";
import { WorkContextLayoutRoute } from "./WorkContextLayoutRoute";
import { WorkConversationRoute } from "./WorkConversationRoute";

vi.mock("@/app/useConnectionApi", async () => {
  const { createApiClient } = await import("@/infra/platform/apiClient");
  const api = createApiClient("https://remote.example");
  return { useConnectionApi: () => ({ connectionId: "remote", api }) };
});
vi.mock("@/app/useWorkspaceNavigation", () => ({ useWorkspaceNavigation: () => ({ openPersonalPage: vi.fn(), openContext: vi.fn() }) }));
vi.mock("@/infra/query/backendSectionQuery", () => ({ useConnectionBackendSectionQuery: () => ({ data: undefined }) }));

vi.mock("@/infra/eventSourceLifecycle", async (importOriginal) => ({
  ...await importOriginal<typeof import("@/infra/eventSourceLifecycle")>(),
  openManagedEventSource: (await import("../../../tests/support/mockEventStream")).mockEventStream,
}));

beforeEach(() => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  vi.stubGlobal("ResizeObserver", class { observe() {} unobserve() {} disconnect() {} });
  vi.stubGlobal("IntersectionObserver", class { observe() {} unobserve() {} disconnect() {} });
  vi.stubGlobal("EventSource", class { addEventListener() {} removeEventListener() {} close() {} });
});
afterEach(() => { vi.unstubAllGlobals(); document.body.innerHTML = ""; });

const target = { connectionId: "remote", contextId: "owner", inferenceId: null };

/** An Agent's page with its conversation, in the state the Host states. */
async function openAgent(facts: { layer: "child" | "workspace"; lifecycle: "open" | "closing" | "closed"; reopens_on_message?: boolean }) {
  vi.stubGlobal("fetch", createDashboardTestFetch(vi.fn(async (input: RequestInfo | URL) => {
    const path = new URL(String(input)).pathname;
    if (path.endsWith("/workspaces")) return Response.json({ observed_at: 1, items: [] });
    if (path.endsWith("/channels")) return Response.json([{ channel_id: "channel", created_at: 1, is_default: true }]);
    if (path.endsWith("/messages")) return Response.json({ messages: [], has_more: false, next_cursor: null, stream_cursor: "empty" });
    if (path.endsWith("/progress")) return Response.json({ context_id: "owner", cursor: "1", observed_at: 1, pending_requests: [], attention_inference_id: null, continuation_conditions: [], plan_counts: null, work_items: [], inferences: [] });
    if (path.endsWith("/personal-context")) return Response.json({ context_id: "personal", responsible: null });
    if (path.endsWith("/state")) return Response.json({ context_id: "owner", status: "idle", control_revision: 1 });
    return Response.json({ context_id: "owner", parent_context_id: "workspace", title: "Reader", instructions: "Read the report", revision: 4, cursor: "1", observed_at: 1, application_count: 0, responsible: null, ...facts });
  })));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const container = document.createElement("div"); document.body.append(container);
  const root = createRoot(container);
  await act(async () => root.render(<QueryClientProvider client={client}><WorkspaceShellStoreProvider><NoticeStoreProvider><WorkContextLayoutRoute target={target} page="progress" onNavigate={vi.fn()}><WorkConversationRoute target={target} focus={null} onNavigate={vi.fn()} /></WorkContextLayoutRoute></NoticeStoreProvider></WorkspaceShellStoreProvider></QueryClientProvider>));
  await act(async () => { await vi.waitFor(() => { expect(container.querySelector("textarea")).not.toBeNull(); expect(container.querySelector(".page-head")?.textContent).toContain("Reader"); }, untilObserved); });
  await act(async () => container.querySelector<HTMLButtonElement>('.personal-work-head [aria-haspopup="menu"]')!.click());
  const menu = [...document.querySelectorAll('[role="menu"] [role="menuitem"]')].map(item => item.textContent);
  return {
    status: container.querySelector(".page-head")!.textContent,
    menu,
    edits: menu.filter(item => item === t("personal.renameWork") || item === t("personal.editInstructions")).length,
    writable: !container.querySelector("textarea")!.disabled,
    close: async () => { await act(async () => root.unmount()); client.clear(); },
  };
}

it("says that a message reopens an Agent Perdura closed, and offers what the Host accepts", async () => {
  const agent = await openAgent({ layer: "child", lifecycle: "closed", reopens_on_message: true });
  expect(agent.status).toContain(t("personal.closedStatus"));
  expect(agent.status).not.toContain(t("personal.archivedStatus"));
  expect([agent.edits, agent.writable]).toEqual([2, true]);
  await agent.close();
});

it("keeps a closing child Agent's message box usable", async () => {
  const agent = await openAgent({ layer: "child", lifecycle: "closing" });
  expect(agent.status).toContain(t("personal.lifecycle.closing"));
  expect([agent.edits, agent.writable]).toEqual([2, true]);
  await agent.close();
});

it.each([
  { layer: "workspace", lifecycle: "closed" }, { layer: "workspace", lifecycle: "closing" }, { layer: "child", lifecycle: "closed" },
] as const)("keeps a $lifecycle $layer that no message reopens read only", async (facts) => {
  const agent = await openAgent(facts);
  expect(agent.status).not.toContain(t("personal.closedStatus"));
  expect(agent.status?.includes(t("personal.archivedStatus"))).toBe(facts.lifecycle === "closed");
  expect([agent.edits, agent.writable]).toEqual([0, false]);
  await agent.close();
});

const WORKSPACE_ACTIONS = [t("personal.archiveWorkspace"), t("personal.restoreWorkspace"), t("personal.deleteWorkspace")];

it.each([
  { layer: "child", lifecycle: "open", offered: [] },
  { layer: "child", lifecycle: "closed", reopens_on_message: true, offered: [] },
  { layer: "child", lifecycle: "closed", offered: [] },
  { layer: "workspace", lifecycle: "open", offered: [WORKSPACE_ACTIONS[0]] },
  { layer: "workspace", lifecycle: "closed", offered: WORKSPACE_ACTIONS.slice(1) },
] as const)("offers a $lifecycle $layer only the workspace actions the Host accepts", async ({ offered, ...facts }) => {
  const agent = await openAgent(facts);
  expect(agent.menu.filter(item => WORKSPACE_ACTIONS.some(action => action === item))).toEqual(offered);
  expect(agent.menu).not.toEqual([]);
  await agent.close();
});
