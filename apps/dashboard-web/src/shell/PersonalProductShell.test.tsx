// @vitest-environment jsdom
import { untilObserved } from "@/__tests__/observedUpdate";
import { createDashboardTestFetch } from "@/__tests__/dashboardTestFetch";
import type { ConversationRequest } from "@/app/workspaceShellStore";
import { act } from "react";
import { createRoot } from "react-dom/client";
import { QueryClient, QueryClientProvider, useMutation } from "@tanstack/react-query";
import type { ContextTarget } from "@/app/contextTarget";
import { conversationSendKey } from "@/domains/personal/useHeaderAgentStatus";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { NoticeStoreProvider } from "@/app/noticeStore";
import { ProductPage } from "@/shell/ProductPage";
import { PersonalProductShell } from "./PersonalProductShell";
import { WorkContextLayoutRoute } from "@/domains/personal/WorkContextLayoutRoute";
import { useAgentPanelStore } from "./agentPanelStore";
import { queryKeys } from "@/infra/query/keys";
import { t } from "@/infra/i18n/t";

const shellIntent = vi.hoisted(() => ({ request: null as ConversationRequest | null }));
const navigation = vi.hoisted(() => ({ openSearch: vi.fn(), closeSearch: vi.fn(), search: vi.fn(), openCenter: vi.fn(), openContext: vi.fn(), openPersonalPage: vi.fn(), goBack: vi.fn(), goForward: vi.fn() }));
const activeConnection = vi.hoisted(() => ({ id: "remote" }));
const workspace = vi.hoisted(() => ({ navigationRevision: 0, activeCenterKind: "work", searchOpen: false, searchQuery: "", selectedContextPage: "progress", selectedContextTarget: { connectionId: "remote", contextId: "work", inferenceId: null } }));
vi.mock("@/app/useWorkspaceNavigation", () => ({ useWorkspaceNavigation: () => navigation }));
vi.mock("@/app/workspaceStore", () => ({ useWorkspaceStore: (select: (state: typeof workspace) => unknown) => select(workspace) }));
vi.mock("@/domains/personal/usePinnedWorkEntries", () => ({ usePinnedWorkEntries: () => [] }));
vi.mock("@/app/clientConnectionState", () => ({ useClientConnectionState: () => ({ activeConnection: { id: "remote", label: "Remote" } }) }));
vi.mock("@/app/useProductUpdateSummary", () => ({ useProductUpdateSummary: () => ({ data: undefined, isPending: true }) }));
vi.mock("@/app/workspaceShellStore", () => ({ useWorkspaceShellStore: () => ({ backupReceipts: [], acknowledgeBackupReceipt: vi.fn(), conversationRequest: shellIntent.request, updateDialogOpen: false, setUpdateDialogOpen: vi.fn() }) }));
vi.mock("./PersonalSpaceCard", () => ({ PersonalSpaceCard: () => null }));
vi.mock("./OverlayStack", () => ({ OverlayStack: () => null }));
vi.mock("./ProductUpdateDialog", () => ({ ProductUpdateDialog: () => null }));
vi.mock("@/app/useConnectionApi", async () => {
  const { createApiClient } = await import("@/infra/platform/apiClient");
  return { useConnectionApi: (requestedId: string | null) => { const id = requestedId ?? activeConnection.id; return { connectionId: id, api: createApiClient(`https://${id}.example`) }; } };
});

beforeEach(() => {
  globalThis.ResizeObserver = class { observe() {} unobserve() {} disconnect() {} };
  shellIntent.request = null;
  useAgentPanelStore.setState({ open: false });
  Object.defineProperty(window, "matchMedia", {configurable: true, value: vi.fn((media: string) => ({matches: true, media, onchange: null, addEventListener: vi.fn(), removeEventListener: vi.fn(), addListener: vi.fn(), removeListener: vi.fn(), dispatchEvent: vi.fn()}))});
});

// The recorded fields a header status reads beside the Runs.
const PROGRESS = { attention_inference_id: null, pending_requests: [], work_items: [], continuation_conditions: [], observed_at: 0 };

describe("connected personal product shell", () => {
  it("creates from the populated Home sidebar through the existing dialog beside the open chat", async () => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true; workspace.activeCenterKind = "home";
    const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } });
    client.setQueryData(queryKeys.personalContext("remote"), { context_id: "personal", responsible: null });
    client.setQueryData(queryKeys.contextDirectory("remote"), { items: [{ context_id: "existing", title: "Existing workspace", availability: "available", layer: "workspace", parent_context_id: "personal", lifecycle: "open", revision: 1 }] });
    const writes: { url: string; body: unknown }[] = [];
    const fetch = vi.fn<typeof globalThis.fetch>().mockImplementation(async (input, options) => {
      if (options?.method === "POST") { writes.push({ url: String(input), body: JSON.parse(String(options.body)) }); return Response.json({ context_id: "created", layer: "workspace", parent_context_id: "personal", title: "Source review", title_source: "manual", instructions: "", lifecycle: "open", revision: 1, responsible: null, application_count: 0, cursor: "1", observed_at: 1 }); }
      return Response.json({ items: [] });
    });
    vi.spyOn(globalThis, "fetch").mockImplementation(createDashboardTestFetch(fetch));
    const container = document.createElement("div"); document.body.append(container); const root = createRoot(container);
    try {
      await act(async () => root.render(<QueryClientProvider client={client}><NoticeStoreProvider><PersonalProductShell conversation={() => <textarea defaultValue="Retained draft" />}><p>Populated Home</p></PersonalProductShell></NoticeStoreProvider></QueryClientProvider>));
      await act(async () => container.querySelector<HTMLButtonElement>(".agent-panel-toggle")?.click());
      expect(container.querySelector(".agent-panel textarea")).not.toBeNull();
      await act(async () => container.querySelector<HTMLButtonElement>('.personal-sidebar [aria-label="Create work"]')?.click());
      const name = document.querySelector("[role=dialog] input");
      expect(name).toBeInstanceOf(HTMLInputElement);
      await act(async () => { Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")?.set?.call(name, "Source review"); name?.dispatchEvent(new Event("input", { bubbles: true })); });
      activeConnection.id = "other";
      await act(async () => root.render(<QueryClientProvider client={client}><NoticeStoreProvider><PersonalProductShell conversation={() => <textarea defaultValue="Retained draft" />}><p>Populated Home</p></PersonalProductShell></NoticeStoreProvider></QueryClientProvider>));
      expect(document.querySelector("[role=dialog] input")).toBe(name);
      await act(async () => document.querySelector("[role=dialog] form")?.dispatchEvent(new Event("submit", { bubbles: true, cancelable: true })));
      expect(writes).toEqual([{ url: "https://remote.example/ui-api/v1/contexts", body: { name: "Source review", instructions: "" } }]);
      await act(async () => { await vi.waitFor(() => expect(navigation.openContext).toHaveBeenCalledWith({ connectionId: "remote", contextId: "created", inferenceId: null }, "progress"), untilObserved); });
    } finally { await act(async () => root.unmount()); container.remove(); client.clear(); vi.restoreAllMocks(); workspace.activeCenterKind = "work"; activeConnection.id = "remote"; }
  });
  it("shows the Agent's activity in the chat column's header", async () => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true; workspace.activeCenterKind = "home";
    const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } });
    client.setQueryData(queryKeys.personalContext("remote"), { context_id: "personal", responsible: null });
    client.setQueryData(queryKeys.contextProgress("remote", "personal"), { ...PROGRESS, inferences: [] });
    const fetch = vi.fn<typeof globalThis.fetch>().mockResolvedValue(Response.json({ items: [] }));
    vi.spyOn(globalThis, "fetch").mockImplementation(createDashboardTestFetch(fetch));
    const container = document.createElement("div"); const root = createRoot(container);
    try {
      await act(async () => root.render(<QueryClientProvider client={client}><NoticeStoreProvider><PersonalProductShell conversation={() => null}><p>Work</p></PersonalProductShell></NoticeStoreProvider></QueryClientProvider>));
      await act(async () => container.querySelector<HTMLButtonElement>(".agent-panel-toggle")?.click());
      const header = container.querySelector(".agent-panel header");
      expect(header?.querySelector(".agent-status-line")?.getAttribute("data-state")).toBe("idle");
      expect(header?.querySelector(".personal-agent-title")?.textContent).toBe(t("personal.personalAgent"));
      await act(async () => { client.setQueryData(queryKeys.contextProgress("remote", "personal"), { ...PROGRESS, inferences: [{ phase: "running" }] }); });
      await act(async () => { await vi.waitFor(() => expect(header?.querySelector(".agent-status-line")?.getAttribute("data-state")).toBe("working"), untilObserved); });
      await act(async () => { client.setQueryData(queryKeys.contextProgress("remote", "personal"), { ...PROGRESS, inferences: [{ phase: "returned" }] }); });
      await act(async () => { await vi.waitFor(() => expect(header?.querySelector(".agent-status-line")?.getAttribute("data-state")).toBe("idle"), untilObserved); });
      expect(header?.querySelector(".agent-status-line")?.textContent).not.toBe("");
    } finally { await act(async () => root.unmount()); client.clear(); vi.restoreAllMocks(); workspace.activeCenterKind = "work"; }
  });
  it.each([
    ["waiting", { inferences: [{ inference_id: "parked", phase: "waiting", admitted_at: 1 }] }],
    ["paused", { paused: true, inferences: [{ inference_id: "parked", phase: "waiting", admitted_at: 1 }] }],
  ] as const)("draws the same dot for a %s workspace in the chat header and the page header", async (state, recorded) => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    const target = { connectionId: "remote", contextId: "work", inferenceId: null };
    const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } });
    client.setQueryData(queryKeys.personalContext("remote"), { context_id: "personal", title: "Perdura", responsible: null });
    client.setQueryData(queryKeys.contextDetail("remote", "work"), { context_id: "work", layer: "workspace", parent_context_id: "personal", title: "Ticker", instructions: "Tick", lifecycle: "open", revision: 1, responsible: null, application_count: 0, cursor: "1", observed_at: 1 });
    client.setQueryData(queryKeys.contextProgress("remote", "work"), { ...PROGRESS, context_id: "work", cursor: "1", waits_only_for_reply: false, ...recorded });
    vi.spyOn(globalThis, "fetch").mockImplementation(createDashboardTestFetch(vi.fn<typeof globalThis.fetch>().mockResolvedValue(Response.json({ items: [] }))));
    const container = document.createElement("div"); document.body.append(container); const root = createRoot(container);
    try {
      await act(async () => root.render(<QueryClientProvider client={client}><NoticeStoreProvider><PersonalProductShell conversation={() => null}><WorkContextLayoutRoute target={target} page="progress" onNavigate={vi.fn()}><p>Overview</p></WorkContextLayoutRoute></PersonalProductShell></NoticeStoreProvider></QueryClientProvider>));
      await act(async () => container.querySelector<HTMLButtonElement>(".agent-panel-toggle")?.click());
      await act(async () => { await vi.waitFor(() => expect(container.querySelector(".personal-work-head .page-head-status .status-dot")).not.toBeNull(), untilObserved); });
      const chat = container.querySelector(".agent-panel header .agent-status-line");
      expect(chat?.getAttribute("data-state")).toBe(state);
      const chatDot = chat?.querySelector(".status-dot")?.className;
      expect(chatDot).toBeDefined();
      expect(chatDot).toBe(container.querySelector(".personal-work-head .page-head-status .status-dot")?.className);
    } finally { await act(async () => root.unmount()); container.remove(); client.clear(); vi.restoreAllMocks(); }
  });
  it("switches the chat recipient between Perdura and a person-supplied title, including Personal", async () => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    workspace.activeCenterKind = "work";
    const previousTarget = workspace.selectedContextTarget;
    workspace.selectedContextTarget = { connectionId: "remote", contextId: "named-work", inferenceId: null };
    const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } });
    const detail = { context_id: "named-work", layer: "workspace", parent_context_id: "personal", title: "Personal", instructions: "Keep the supplied title", lifecycle: "open", revision: 1, responsible: null, application_count: 0, cursor: "1", observed_at: 1 };
    client.setQueryData(queryKeys.personalContext("remote"), { context_id: "personal", title: "Perdura", responsible: null });
    client.setQueryData(queryKeys.contextDetail("remote", "named-work"), detail);
    client.setQueryData(queryKeys.contextProgress("remote", "named-work"), { ...PROGRESS, inferences: [] });
    client.setQueryData(queryKeys.contextProgress("remote", "personal"), { ...PROGRESS, inferences: [] });
    const fetch = vi.fn<typeof globalThis.fetch>().mockResolvedValue(Response.json({ items: [] }));
    vi.spyOn(globalThis, "fetch").mockImplementation(createDashboardTestFetch(fetch));
    const container = document.createElement("div");
    document.body.append(container);
    const root = createRoot(container);
    const title = () => container.querySelector(".agent-panel .personal-agent-title")?.textContent;
    const choiceLabels = () => [...document.querySelectorAll("[role=menuitemradio]")].map((item) => item.textContent);
    const choose = async (label: string) => {
      await act(async () => container.querySelector<HTMLButtonElement>(".personal-agent-selector")?.click());
      await act(async () => [...document.querySelectorAll<HTMLButtonElement>("[role=menuitemradio]")].find((item) => item.textContent === label)?.click());
    };
    const view = () => <QueryClientProvider client={client}><NoticeStoreProvider><PersonalProductShell conversation={() => <p>Conversation</p>}><p>Work page</p></PersonalProductShell></NoticeStoreProvider></QueryClientProvider>;
    try {
      await act(async () => root.render(view()));
      await act(async () => container.querySelector<HTMLButtonElement>(".agent-panel-toggle")?.click());
      expect(title()).toBe("Personal");
      await act(async () => container.querySelector<HTMLButtonElement>(".personal-agent-selector")?.click());
      expect(choiceLabels()).toEqual(["Perdura", "Personal"]);
      await act(async () => [...document.querySelectorAll<HTMLButtonElement>("[role=menuitemradio]")].find((item) => item.textContent === "Perdura")?.click());
      expect(title()).toBe("Perdura");
      await act(async () => { client.setQueryData(queryKeys.personalContext("remote"), { context_id: "personal", title: "Current title", responsible: null }); });
      await vi.waitFor(() => expect(title()).toBe("Current title"), untilObserved);
      await choose("Personal");
      expect(title()).toBe("Personal");
      await act(async () => { client.setQueryData(queryKeys.contextDetail("remote", "named-work"), { ...detail, title: " ", revision: 2 }); });
      await act(async () => { await vi.waitFor(() => expect(title()).toBe(detail.instructions), untilObserved); });
      workspace.selectedContextTarget = { connectionId: "remote", contextId: "personal", inferenceId: null };
      client.setQueryData(queryKeys.contextDetail("remote", "personal"), { ...detail, context_id: "personal", layer: "personal", parent_context_id: null, title: "Current title" });
      await act(async () => root.render(view()));
      expect(title()).toBe("Current title");
      expect(container.querySelector(".personal-agent-selector")).toBeNull();
    } finally {
      workspace.selectedContextTarget = previousTarget;
      workspace.activeCenterKind = "work";
      await act(async () => root.unmount());
      container.remove();
      client.clear();
      vi.restoreAllMocks();
    }
  });
  it("reads working from the moment a message is sent until the progress shows the Run it started", async () => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true; workspace.activeCenterKind = "home";
    const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } });
    const progressKey = queryKeys.contextProgress("remote", "personal");
    client.setQueryData(queryKeys.personalContext("remote"), { context_id: "personal", responsible: null });
    client.setQueryData(progressKey, { ...PROGRESS, inferences: [{ inference_id: "earlier", phase: "returned", admitted_at: 1 }] });
    const fetch = vi.fn<typeof globalThis.fetch>().mockResolvedValue(Response.json({ items: [] }));
    vi.spyOn(globalThis, "fetch").mockImplementation(createDashboardTestFetch(fetch));
    const deliveries: { resolve: () => void; reject: (error: Error) => void }[] = [];
    function Composer({ target }: { target: ContextTarget }) {
      const send = useMutation({ mutationKey: conversationSendKey(target.connectionId, target.contextId), mutationFn: () => new Promise<void>((resolve, reject) => { deliveries.push({ resolve, reject }); }) });
      return <button data-send onClick={() => { send.mutate(); }}>Send</button>;
    }
    const container = document.createElement("div"); const root = createRoot(container);
    const state = () => container.querySelector(".agent-panel header .agent-status-line")?.getAttribute("data-state");
    // The mutation cache tells its observers on the next task, as it does in the browser.
    const settled = async () => { await act(async () => { await new Promise((resolve) => setTimeout(resolve, 0)); }); return state(); };
    try {
      await act(async () => root.render(<QueryClientProvider client={client}><NoticeStoreProvider><PersonalProductShell conversation={(target) => <Composer target={target} />}><p>Work</p></PersonalProductShell></NoticeStoreProvider></QueryClientProvider>));
      await act(async () => container.querySelector<HTMLButtonElement>(".agent-panel-toggle")?.click());
      expect(state()).toBe("idle");
      await act(async () => container.querySelector<HTMLButtonElement>("[data-send]")?.click());
      expect(await settled()).toBe("working");
      await act(async () => { deliveries[0]?.resolve(); });
      expect(await settled()).toBe("working");
      await act(async () => { client.setQueryData(progressKey, { ...PROGRESS, inferences: [{ inference_id: "earlier", phase: "returned", admitted_at: 1 }] }); });
      expect(await settled()).toBe("working");
      await act(async () => { client.setQueryData(progressKey, { ...PROGRESS, inferences: [{ inference_id: "earlier", phase: "returned", admitted_at: 1 }, { inference_id: "answer", phase: "returned", admitted_at: 2 }] }); });
      expect(await settled()).toBe("idle");
      await act(async () => container.querySelector<HTMLButtonElement>("[data-send]")?.click());
      expect(await settled()).toBe("working");
      await act(async () => { deliveries[1]?.reject(new Error("refused")); });
      expect(await settled()).toBe("idle");
      // An earlier failure the progress still states is not what the new message started.
      const failed = [{ inference_id: "earlier", phase: "failed", admitted_at: 1, failure: "Refused", failure_cause: null }];
      await act(async () => { client.setQueryData(progressKey, { ...PROGRESS, attention_inference_id: "earlier", inferences: failed }); });
      expect(await settled()).toBe("failed");
      await act(async () => container.querySelector<HTMLButtonElement>("[data-send]")?.click());
      await act(async () => { deliveries[2]?.resolve(); });
      await act(async () => { client.setQueryData(progressKey, { ...PROGRESS, attention_inference_id: "earlier", inferences: [...failed] }); });
      expect(await settled()).toBe("working");
      await act(async () => { client.setQueryData(progressKey, { ...PROGRESS, attention_inference_id: "earlier", inferences: [{ inference_id: "retry", phase: "queued", admitted_at: 3 }, ...failed] }); });
      expect(await settled()).toBe("working");
    } finally { await act(async () => root.unmount()); client.clear(); vi.restoreAllMocks(); workspace.activeCenterKind = "work"; }
  });
  it("keeps the global canvas free of a topbar and opens Search from navigation and keyboard", async () => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true; workspace.activeCenterKind = "home";
    const fetch = vi.fn<typeof globalThis.fetch>().mockResolvedValue(Response.json({ context_id: "personal", responsible: null }));
    vi.spyOn(globalThis, "fetch").mockImplementation(createDashboardTestFetch(fetch));
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const container = document.createElement("div"); document.body.append(container); const root = createRoot(container);
    await act(async () => root.render(<QueryClientProvider client={client}><NoticeStoreProvider><PersonalProductShell conversation={() => null}><ProductPage className="personal-home"><p>Content</p></ProductPage></PersonalProductShell></NoticeStoreProvider></QueryClientProvider>));
    expect(container.querySelectorAll(".personal-product-navigation-toggle")).toHaveLength(1);
    expect(container.querySelector(".personal-product-topbar")).toBeNull();
    await act(async () => [...container.querySelectorAll("button")].find((button) => button.textContent === "Search")?.click());
    expect(navigation.openSearch).toHaveBeenCalled();
    navigation.openSearch.mockClear();
    await act(async () => window.dispatchEvent(new KeyboardEvent("keydown", { key: "k", metaKey: true, cancelable: true })));
    expect(navigation.openSearch).toHaveBeenCalledOnce();
    await act(async () => root.unmount()); container.remove(); client.clear(); vi.restoreAllMocks(); workspace.activeCenterKind = "work";
  });
});

it("keeps drawer popups open and closes navigation on the canonical navigation commit", async () => {
  const { PersonalWorkspaceFrame } = await import("./PersonalWorkspaceFrame");
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  const container = document.createElement("div"); const root = createRoot(container);
  const popup = vi.fn();
  const view = (navigationRevision: number) => <PersonalWorkspaceFrame navigationRevision={navigationRevision} chatToggle={null} panel={null} panelWidth={390} inlineConversation={false} sidebar={() => <button onClick={popup}>Connection options</button>} title={<h1>Work</h1>}><p>Body</p></PersonalWorkspaceFrame>;
  await act(async () => root.render(view(0)));
  const toggle = container.querySelector<HTMLButtonElement>(".personal-product-navigation-toggle");
  await act(async () => toggle?.click());
  await act(async () => [...container.querySelectorAll(".personal-product-sidebar button")].find((button) => button.textContent === "Connection options")?.dispatchEvent(new MouseEvent("click", { bubbles: true })));
  expect(popup).toHaveBeenCalledOnce();
  expect(toggle?.getAttribute("aria-expanded")).toBe("true");
  await act(async () => root.render(view(1)));
  expect(toggle?.getAttribute("aria-expanded")).toBe("false");
  await act(async () => toggle?.click());
  expect(toggle?.getAttribute("aria-expanded")).toBe("true");
  await act(async () => root.render(view(2)));
  expect(toggle?.getAttribute("aria-expanded")).toBe("false");
  await act(async () => root.unmount());
});

it("opens the chat column on an incoming Personal conversation beside the unchanged body and closes the navigation drawer", async () => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  activeConnection.id = "remote"; workspace.activeCenterKind = "work";
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } });
  client.setQueryData(queryKeys.personalContext("remote"), { context_id: "personal", responsible: null });
  client.setQueryData(queryKeys.contextDirectory("remote"), { items: [] });
  client.setQueryData(queryKeys.contextProgress("remote", "personal"), { ...PROGRESS, inferences: [] });
  const fetch = vi.fn<typeof globalThis.fetch>().mockResolvedValue(Response.json({ items: [] }));
  vi.spyOn(globalThis, "fetch").mockImplementation(createDashboardTestFetch(fetch));
  const container = document.createElement("div"); document.body.append(container); const root = createRoot(container);
  const view = () => <QueryClientProvider client={client}><NoticeStoreProvider><PersonalProductShell conversation={() => <textarea defaultValue="Retained incoming draft" />}><p>Current workspace body</p></PersonalProductShell></NoticeStoreProvider></QueryClientProvider>;
  try {
    await act(async () => root.render(view()));
    await act(async () => container.querySelector<HTMLButtonElement>(".personal-product-navigation-toggle")?.click());
    expect(container.querySelector(".personal-product-navigation-toggle")?.getAttribute("aria-expanded")).toBe("true");
    const revision = workspace.navigationRevision;
    shellIntent.request = { target: { connectionId: "remote", contextId: "personal", inferenceId: null }, focus: { kind: "message", channelId: "operator", messageId: "incoming-exact-message" }, sequence: 20 };
    await act(async () => root.render(view()));
    expect(workspace.navigationRevision).toBe(revision);
    expect(container.querySelector(".agent-panel .personal-agent-title")?.textContent).toBe(t("personal.personalAgent"));
    expect(container.querySelector(".personal-product-navigation-toggle")?.getAttribute("aria-expanded")).toBe("false");
    expect(container.querySelector(".personal-product-content")?.textContent).toBe("Current workspace body");
    expect(container.querySelector<HTMLTextAreaElement>(".agent-panel textarea")?.value).toBe("Retained incoming draft");
  } finally { await act(async () => root.unmount()); container.remove(); client.clear(); vi.restoreAllMocks(); }
});


it("retains a known workspace name while visibly marking its unavailable state", async () => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  activeConnection.id = "remote"; workspace.activeCenterKind = "home";
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } });
  const key = queryKeys.contextDirectory("remote");
  const item = { context_id: "known-work", layer: "workspace", parent_context_id: "personal", title: "Research", instructions: "Review sources", lifecycle: "open", revision: 1, availability: "available" };
  client.setQueryData(queryKeys.personalContext("remote"), { context_id: "personal", responsible: null });
  client.setQueryData(key, { items: [item] });
  const fetch = vi.fn<typeof globalThis.fetch>().mockResolvedValue(Response.json({ items: [] }));
  vi.spyOn(globalThis, "fetch").mockImplementation(createDashboardTestFetch(fetch));
  const container = document.createElement("div"), root = createRoot(container);
  try {
    await act(async () => root.render(<QueryClientProvider client={client}><NoticeStoreProvider><PersonalProductShell conversation={() => <p>Conversation</p>}><p>Home</p></PersonalProductShell></NoticeStoreProvider></QueryClientProvider>));
    client.setQueryData(queryKeys.contextDetail("remote", "known-work"), { ...item, cursor: "cached", observed_at: 1, application_count: 0, responsible: null });
    await act(async () => { client.setQueryData(key, { items: [{ ...item, title: null, instructions: null, lifecycle: null, revision: null, availability: "unavailable" }] }); });
    await vi.waitFor(() => expect(container.querySelector(".personal-workspace-unavailable")?.textContent).toBe("Unavailable"), untilObserved);
    expect(container.querySelector(".personal-workspace-name")?.textContent).toBe("Research");
    expect(container.querySelector(".personal-sidebar-pins .sidebar-row-marker svg")).not.toBeNull();
    await act(async () => { client.setQueryData(key, { items: [{ ...item, title: null }] }); });
    await act(async () => { await vi.waitFor(() => expect(container.querySelector(".personal-workspace-name")?.textContent).toBe("Work source"), untilObserved); });
    expect(container.querySelector(".personal-workspace-unavailable")).toBeNull();
  } finally { await act(async () => root.unmount()); client.clear(); vi.restoreAllMocks(); }
});
