// @vitest-environment jsdom
import { untilObserved, untilSettled } from "@/__tests__/observedUpdate";
import { createDashboardTestFetch } from "@/__tests__/dashboardTestFetch";
import { act } from "react";
import { createRoot } from "react-dom/client";
import { QueryClient, QueryClientProvider, useMutation } from "@tanstack/react-query";
import { describe, expect, it, vi } from "vitest";
import { useWorkspaceStore } from "@/app/workspaceStore";
import { queryKeys } from "@/infra/query/keys";
import { WorkspaceShellStoreProvider } from "@/app/workspaceShellStore";
import { NoticeStoreProvider } from "@/app/noticeStore";
import { conversationSendKey } from "./useHeaderAgentStatus";
import { WorkContextLayoutRoute } from "./WorkContextLayoutRoute";
import { PersonalHomeRoute, WorkProgressRoute } from "./PersonalProgressRoutes";
import { t } from "@/infra/i18n/t";
import { Locale, getLocale, setLocale } from "@/infra/i18n/locale";

const availability = vi.hoisted(() => ({ connected: true }));
const navigation = vi.hoisted(() => ({ openPersonalPage: vi.fn(), openContext: vi.fn() }));

vi.mock("@/app/useConnectionApi", async () => {
  const { createApiClient } = await import("@/infra/platform/apiClient");
  return { useConnectionApi: () => ({ connectionId: "remote", api: availability.connected ? createApiClient("https://remote.example") : null }) };
});
vi.mock("@/app/useWorkspaceNavigation", () => ({
  useWorkspaceNavigation: () => navigation,
}));

describe("native work layout", () => {
  it.each([
    { contextId: "personal", personal: true, title: "Perdura" },
    { contextId: "personal", personal: true, title: "Current title" },
    { contextId: "owner", personal: false, title: "Research" },
  ])("describes the Personal Agent instead of showing its system instructions (%o)", async ({ contextId, personal, title }) => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    availability.connected = true;
    const instructions = personal ? "You are the user's entry point. Handle small, bounded requests yourself." : "Prepare the report";
    const detail = {
      context_id: contextId, layer: personal ? "personal" : "workspace", parent_context_id: null, title, instructions, lifecycle: "open", revision: 2, cursor: "cursor", observed_at: 1, application_count: 0,
      responsible: { endpoint_id: "endpoint", display_name: "Assistant", role: "Personal assistant", driver: { kind: "llm", description: "", model_id: null } },
    };
    const fetch = vi.fn<typeof globalThis.fetch>().mockImplementation(async (input) => String(input).includes("/personal-context") ? Response.json({ ...detail, context_id: "personal" }) : Response.json(detail));
    vi.spyOn(globalThis, "fetch").mockImplementation(createDashboardTestFetch(fetch));
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    client.setQueryData(queryKeys.contextDetail("remote", contextId), detail);
    client.setQueryData(queryKeys.personalContext("remote"), { ...detail, context_id: "personal" });
    const container = document.createElement("div");
    const root = createRoot(container);
    try {
      await act(async () => root.render(<QueryClientProvider client={client}><WorkspaceShellStoreProvider><NoticeStoreProvider><WorkContextLayoutRoute target={{ connectionId: "remote", contextId, inferenceId: null }} page="settings" onNavigate={vi.fn()}><p>Body</p></WorkContextLayoutRoute></NoticeStoreProvider></WorkspaceShellStoreProvider></QueryClientProvider>));
      await vi.waitFor(() => expect(container.querySelector(".personal-work-head h1")).not.toBeNull(), untilObserved);
      const description = container.querySelector(".personal-progress-goal")?.textContent ?? "";
      if (personal) {
        expect(description).toBe(t("personal.personalAgentDescription"));
        expect(container.querySelector(".page-head-title")?.textContent).toBe(title);
        expect(container.textContent).not.toContain(instructions);
      } else {
        expect(description).toContain(instructions);
      }
    } finally {
      await act(async () => root.unmount());
      client.clear();
      vi.restoreAllMocks();
    }
  });

  it("retains the work editor when a loaded Context refresh fails", async () => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    const detail = {
      context_id: "owner", layer: "workspace", parent_context_id: null, title: "Research", instructions: "Prepare the report", lifecycle: "open", revision: 2, cursor: "cursor", observed_at: 1, application_count: 0,
      responsible: { endpoint_id: "endpoint", display_name: "Research lead", role: "Research", driver: { kind: "llm", description: "Research driver", model_id: null } },
    };
    let rejectContext = false;
    const fetch = vi.fn<typeof globalThis.fetch>().mockImplementation(async (input) => rejectContext && String(input).endsWith("/contexts/owner") ? new Response("Context revision changed", { status: 409 }) : Response.json(detail));
    vi.spyOn(globalThis, "fetch").mockImplementation(createDashboardTestFetch(fetch));
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const key = queryKeys.contextDetail("remote", "owner");
    client.setQueryData(key, detail);
    const container = document.createElement("div");
    const root = createRoot(container);
    try {
      await act(async () => root.render(<QueryClientProvider client={client}><WorkspaceShellStoreProvider><NoticeStoreProvider><WorkContextLayoutRoute target={{ connectionId: "remote", contextId: "owner", inferenceId: null }} page="settings" onNavigate={vi.fn()}><input aria-label="Draft" defaultValue="Initial draft" /></WorkContextLayoutRoute></NoticeStoreProvider></WorkspaceShellStoreProvider></QueryClientProvider>));
      const editor = container.querySelector<HTMLInputElement>('[aria-label="Draft"]');
      if (editor === null) throw new Error("The loaded editor was not rendered");
      editor.value = "Unsubmitted edit";
      await vi.waitFor(() => expect(client.getQueryState(key)?.fetchStatus).toBe("idle"), untilObserved);
      rejectContext = true;
      await act(async () => { await client.refetchQueries({ queryKey: key, exact: true }); });
      await vi.waitFor(() => {
        expect(client.getQueryState(key)?.status).toBe("error");
        expect(container.querySelector('[aria-label="Draft"]')).toBe(editor);
        expect(editor.value).toBe("Unsubmitted edit");
        expect(container.querySelectorAll(".product-page")).toHaveLength(1);
      }, untilObserved);
      rejectContext = false;
      await act(async () => { await client.refetchQueries({ queryKey: key, exact: true }); });
      await vi.waitFor(() => {
        expect(client.getQueryState(key)?.status).toBe("success");
        expect(container.querySelector('[aria-label="Draft"]')).toBe(editor);
        expect(editor.value).toBe("Unsubmitted edit");
      }, untilObserved);
    } finally {
      await act(async () => root.unmount());
      client.clear();
      vi.restoreAllMocks();
    }
  });

  it.each(["loading", "failed", "disconnected"] as const)("keeps the %s state inside the product page body", async (state) => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    availability.connected = state !== "disconnected";
    const fetch = vi.fn<typeof globalThis.fetch>();
    vi.spyOn(globalThis, "fetch").mockImplementation(createDashboardTestFetch(fetch));
    if (state === "loading") fetch.mockImplementation(() => new Promise<Response>(() => {}));
    else fetch.mockResolvedValue(new Response("Unavailable", { status: 400 }));
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const container = document.createElement("div");
    const root = createRoot(container);
    const navigate = vi.fn();
    try {
      await act(async () => root.render(<QueryClientProvider client={client}><WorkspaceShellStoreProvider><NoticeStoreProvider><WorkContextLayoutRoute target={{ connectionId: "remote", contextId: "owner", inferenceId: null }} page="progress" onNavigate={navigate}><p>Work body</p></WorkContextLayoutRoute></NoticeStoreProvider></WorkspaceShellStoreProvider></QueryClientProvider>));
      // A loading read never answers, so the wait is for the page body each state shows.
      await act(async () => { await vi.waitFor(() => expect(container.querySelector(".product-page-canvas")?.textContent).toBeTruthy(), untilObserved); });
      if (state === "failed") await act(async () => { await vi.waitFor(() => expect(container.textContent).toContain("Work body"), untilObserved); });
      expect(container.querySelectorAll(".product-page")).toHaveLength(1);
      expect(container.querySelector(".product-page-canvas")?.textContent).toBeTruthy();
      if (state === "failed") expect(container.textContent).toContain("Work body");
      else expect(container.textContent).not.toContain("Work body");
      expect(container.querySelectorAll(".personal-work-navigation button")).toHaveLength(5);
      expect(container.querySelector('.personal-work-navigation [aria-current="page"]')?.textContent).toBe("Overview");
      if (state === "loading") {
        expect(container.querySelector('.personal-work-loading[aria-busy="true"] h2')?.textContent).toBe("Overview");
      }
      await act(async () => [...container.querySelectorAll<HTMLButtonElement>(".personal-work-navigation button")].find(button => button.textContent === "Files")?.click());
      expect(navigate).toHaveBeenCalledWith({ connectionId: "remote", contextId: "owner", inferenceId: null }, "files");
    } finally {
      await act(async () => root.unmount());
      client.clear();
      vi.restoreAllMocks();
      availability.connected = true;
    }
  });

  it("reads the selected owner and leaves execution scope when opening a Context page", async () => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    const fetch = vi.fn<typeof globalThis.fetch>().mockImplementation(async () => new Response(JSON.stringify({
      context_id: "owner", layer: "workspace", parent_context_id: null, title: "Research", instructions: "Prepare the report", lifecycle: "open", revision: 2, cursor: "cursor", observed_at: 1, application_count: 0,
      responsible: { endpoint_id: "endpoint", display_name: "Research lead", role: "Research", driver: { kind: "llm", description: "Research driver", model_id: null } },
    }), { headers: { "content-type": "application/json" } }));
    vi.spyOn(globalThis, "fetch").mockImplementation(createDashboardTestFetch(fetch));
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const onNavigate = vi.fn();
    const container = document.createElement("div");
    const root = createRoot(container);
    await act(async () => root.render(<QueryClientProvider client={client}><WorkspaceShellStoreProvider><NoticeStoreProvider><WorkContextLayoutRoute target={{ connectionId: "remote", contextId: "owner", inferenceId: "run" }} page="records" onNavigate={onNavigate}><p>Execution body</p></WorkContextLayoutRoute></NoticeStoreProvider></WorkspaceShellStoreProvider></QueryClientProvider>));
    await untilSettled(client);
    expect(fetch.mock.calls[0]?.[0]).toBe("https://remote.example/ui-api/v1/contexts/owner");
    expect(container.querySelectorAll(".product-page")).toHaveLength(1);
    const applications = Array.from(container.querySelectorAll("button")).find((button) => button.textContent === t("personal.views.applications"));
    await act(async () => applications?.click());
    expect(onNavigate).toHaveBeenCalledWith({ connectionId: "remote", contextId: "owner", inferenceId: null }, "applications");
    const settings = Array.from(container.querySelectorAll("button")).find((button) => button.textContent === "Settings");
    await act(async () => settings?.click());
    expect(onNavigate).toHaveBeenLastCalledWith({ connectionId: "remote", contextId: "owner", inferenceId: null }, "settings");
    await act(async () => root.render(<QueryClientProvider client={client}><WorkspaceShellStoreProvider><NoticeStoreProvider><WorkContextLayoutRoute target={{ connectionId: "remote", contextId: "owner", inferenceId: null }} page="settings" onNavigate={onNavigate}><p>Context settings</p></WorkContextLayoutRoute></NoticeStoreProvider></WorkspaceShellStoreProvider></QueryClientProvider>));
    await act(async () => root.unmount());
    client.clear();
    vi.restoreAllMocks();
  });

  it("archives the workspace from its visible head action", async () => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    const sent: string[] = [];
    const detail = {
      context_id: "owner", layer: "workspace", parent_context_id: "personal", title: "Research", instructions: "Prepare the report", lifecycle: "open", revision: 2, cursor: "cursor", observed_at: 1, application_count: 0,
      responsible: { endpoint_id: "endpoint", display_name: "Research lead", role: "Research", driver: { kind: "llm", description: "Research driver", model_id: null } },
    };
    const fetch = vi.fn<typeof globalThis.fetch>().mockImplementation(async (input, init) => {
      const url = String(input);
      const method = init?.method ?? "GET";
      if (method === "POST") {
        sent.push(url);
        return new Response(JSON.stringify({ workspace_id: "owner", revision: 3, lifecycle: "closed", cursor: "cursor" }), { headers: { "content-type": "application/json" } });
      }
      if (url.endsWith("/workspaces")) {
        return new Response(JSON.stringify({ observed_at: 1, items: [{ context_id: "owner", layer: "workspace", parent_context_id: "personal", availability: "available", title: "Research", instructions: "Prepare the report", lifecycle: "open", revision: 2 }] }), { headers: { "content-type": "application/json" } });
      }
      if (url.includes("/progress")) {
        return new Response(JSON.stringify({ context_id: "owner", work_items: [], latest_inference: null }), { headers: { "content-type": "application/json" } });
      }
      if (url.includes("/state")) {
        return new Response(JSON.stringify({ context_id: "owner", status: "idle", control_revision: 1 }), { headers: { "content-type": "application/json" } });
      }
      return new Response(JSON.stringify(detail), { headers: { "content-type": "application/json" } });
    });
      vi.spyOn(globalThis, "fetch").mockImplementation(createDashboardTestFetch(fetch));
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const container = document.createElement("div");
    const root = createRoot(container);
    await act(async () => root.render(<QueryClientProvider client={client}><WorkspaceShellStoreProvider><NoticeStoreProvider><WorkContextLayoutRoute target={{ connectionId: "remote", contextId: "owner", inferenceId: null }} page="progress" onNavigate={vi.fn()}><p>Work body</p></WorkContextLayoutRoute></NoticeStoreProvider></WorkspaceShellStoreProvider></QueryClientProvider>));
    await untilSettled(client);
    document.body.append(container);
    expect(container.querySelectorAll(".personal-work-head .page-head-title button")).toHaveLength(1);
    await act(async () => container.querySelector<HTMLButtonElement>('.personal-work-head [aria-haspopup="menu"]')?.click());
    const items = [...document.querySelectorAll<HTMLElement>('[role="menu"] [role="menuitem"]')];
    expect(items.every(item => (item.textContent ?? "") !== "")).toBe(true);
    expect(items.some(item => item.getAttribute("data-action") === "pause")).toBe(true);
    const archive = document.querySelector<HTMLButtonElement>('[role="menu"] [aria-label="Archive"]');
    expect(archive).not.toBeNull();
    expect(container.querySelector(".personal-work-head h1")?.textContent).toBe("Research");
    await act(async () => { archive?.focus(); archive?.click(); });
    expect(document.querySelector('[role="dialog"]')).not.toBeNull();
    await act(async () => [...document.querySelectorAll<HTMLButtonElement>("button")].find(button => button.textContent === "Cancel")?.click());
    const opener = container.querySelector<HTMLButtonElement>('.personal-work-head [aria-haspopup="menu"]');
    expect(document.activeElement).toBe(opener);
    await act(async () => opener?.click());
    await act(async () => document.querySelector<HTMLButtonElement>('[role="menu"] [aria-label="Archive"]')?.click());
    await act(async () => [...document.querySelectorAll<HTMLButtonElement>("button")].find(button => button.textContent === "Archive workspace")?.click());
    await untilSettled(client);
    expect(sent.some((url) => url.includes("/workspaces/owner:archive"))).toBe(true);
    await act(async () => root.unmount());
    container.remove();
    client.clear();
    vi.restoreAllMocks();
  });

  it("restores an archived workspace from the head and deletes it after confirm", async () => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    navigation.openPersonalPage.mockReset();
    useWorkspaceStore.setState({ activeCenterKind: "work", selectedContextTarget: { connectionId: "remote", contextId: "owner", inferenceId: null } });
    const sent: string[] = [];
    const detail = {
      context_id: "owner", layer: "workspace", parent_context_id: "personal", title: "Research", instructions: "Prepare the report", lifecycle: "closed", revision: 4, cursor: "cursor", observed_at: 1, application_count: 0,
      responsible: { endpoint_id: "endpoint", display_name: "Research lead", role: "Research", driver: { kind: "llm", description: "Research driver", model_id: null } },
    };
    const fetch = vi.fn<typeof globalThis.fetch>().mockImplementation(async (input, init) => {
      const url = String(input);
      const method = init?.method ?? "GET";
      if (method === "POST") {
        sent.push(url);
        return new Response(JSON.stringify(url.includes(":delete")
          ? { workspace_id: "owner", deleted_context_ids: ["owner"], phase: "deleted" }
          : { workspace_id: "owner", revision: 5, lifecycle: "open", cursor: "cursor" }), { headers: { "content-type": "application/json" } });
      }
      if (url.endsWith("/workspaces")) {
        return new Response(JSON.stringify({ observed_at: 1, items: [{ context_id: "owner", layer: "workspace", parent_context_id: "personal", availability: "available", title: "Research", instructions: "Prepare the report", lifecycle: "closed", revision: 4 }] }), { headers: { "content-type": "application/json" } });
      }
      if (url.includes("/progress")) {
        return new Response(JSON.stringify({ context_id: "owner", work_items: [], latest_inference: null }), { headers: { "content-type": "application/json" } });
      }
      if (url.includes("/state")) {
        return new Response(JSON.stringify({ context_id: "owner", status: "idle", control_revision: 1 }), { headers: { "content-type": "application/json" } });
      }
      return new Response(JSON.stringify(detail), { headers: { "content-type": "application/json" } });
    });
      vi.spyOn(globalThis, "fetch").mockImplementation(createDashboardTestFetch(fetch));
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const container = document.createElement("div");
    document.body.append(container);
    const root = createRoot(container);
    await act(async () => root.render(<QueryClientProvider client={client}><WorkspaceShellStoreProvider><NoticeStoreProvider><WorkContextLayoutRoute target={{ connectionId: "remote", contextId: "owner", inferenceId: null }} page="progress" onNavigate={vi.fn()}><p>Work body</p></WorkContextLayoutRoute></NoticeStoreProvider></WorkspaceShellStoreProvider></QueryClientProvider>));
    await untilSettled(client);
    expect(container.querySelector(".page-head")?.textContent).toContain("Archived");
    const openMenu = async () => { await act(async () => container.querySelector<HTMLButtonElement>('.personal-work-head [aria-haspopup="menu"]')?.click()); };
    await openMenu();
    const restore = [...document.querySelectorAll<HTMLButtonElement>('[role="menu"] [role="menuitem"]')][0];
    expect(restore).toBeDefined();
    await act(async () => restore?.click());
    await untilSettled(client);
    expect(sent.some((url) => url.includes("/workspaces/owner:restore"))).toBe(true);
    await openMenu();
    await act(async () => document.querySelector<HTMLButtonElement>('[role="menu"] [aria-label="Delete"]')?.click());
    await act(async () => [...document.querySelectorAll("button")].find((button) => button.textContent === "Delete permanently")?.click());
    await untilSettled(client);
    expect(sent.some((url) => url.includes("/workspaces/owner:delete"))).toBe(true);
    expect(navigation.openPersonalPage).toHaveBeenCalledWith("home");
    await act(async () => root.unmount());
    container.remove();
    client.clear();
    vi.restoreAllMocks();
  });

});

it("keeps the workspace heading, status, and instructions when switching tabs", async () => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  const fetch = vi.fn<typeof globalThis.fetch>().mockImplementation(() => new Promise<Response>(() => {}));
  vi.spyOn(globalThis, "fetch").mockImplementation(createDashboardTestFetch(fetch));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } });
  client.setQueryData(queryKeys.contextDetail("remote", "owner"), { context_id: "owner", layer: "workspace", parent_context_id: null, title: "Research", instructions: "Prepare the report", lifecycle: "open", revision: 2, cursor: "cursor", observed_at: 1, application_count: 0, responsible: null });
  client.setQueryData(queryKeys.contextProgress("remote", "owner"), { context_id: "owner", observed_at: 1, cursor: "cursor", pending_requests: [], inferences: [], attention_inference_id: null, continuation_conditions: [], plan_counts: { completed: 3, total: 7 }, work_items: [{ context_id: "owner", work_item_id: "active-item", goal: "Compare recorded sources", phase: "active", refs: [], codeRuns: [], done_when: null, result_ids: [], wait: null }] });
  const container = document.createElement("div"), root = createRoot(container), onNavigate = vi.fn();
  try {
    await act(async () => root.render(<QueryClientProvider client={client}><WorkspaceShellStoreProvider><NoticeStoreProvider><WorkContextLayoutRoute target={{ connectionId: "remote", contextId: "owner", inferenceId: null }} page="progress" onNavigate={onNavigate}><p>Work list</p></WorkContextLayoutRoute></NoticeStoreProvider></WorkspaceShellStoreProvider></QueryClientProvider>));
    expect(container.querySelector(".personal-work-head h1")?.textContent).toBe("Research");
    expect(container.querySelector(".page-head-meta")).toBeNull();
    const overview = container.querySelector(".personal-work-head");
    expect(overview?.querySelector(".personal-work-goal-text")?.textContent).toBe("Prepare the report");
    expect(overview?.querySelectorAll(".page-head-status")).toHaveLength(1);
    const overviewText = overview?.textContent;
    for (const page of ["files", "settings", "applications", "triggers"] as const) {
      await act(async () => root.render(<QueryClientProvider client={client}><WorkspaceShellStoreProvider><NoticeStoreProvider><WorkContextLayoutRoute target={{ connectionId: "remote", contextId: "owner", inferenceId: null }} page={page} onNavigate={onNavigate}><p>Selected task body</p></WorkContextLayoutRoute></NoticeStoreProvider></WorkspaceShellStoreProvider></QueryClientProvider>));
      const compactHead = container.querySelector(".personal-work-head");
      expect(compactHead?.textContent).toBe(overviewText);
      expect(compactHead?.querySelector(".page-head-meta")).toBeNull();
      expect(compactHead?.querySelector('[aria-haspopup="menu"]')).not.toBeNull();
      expect(container.querySelectorAll(".personal-work-navigation button")).toHaveLength(5);
      await act(async () => container.querySelector<HTMLButtonElement>(".personal-work-primary-tabs button")?.click());
      expect(onNavigate).toHaveBeenLastCalledWith({ connectionId: "remote", contextId: "owner", inferenceId: null }, "progress");
    }
    await act(async () => root.render(<QueryClientProvider client={client}><WorkspaceShellStoreProvider><NoticeStoreProvider><WorkContextLayoutRoute target={{ connectionId: "remote", contextId: "owner", inferenceId: null }} page="progress" onNavigate={onNavigate}><p>Work list</p></WorkContextLayoutRoute></NoticeStoreProvider></WorkspaceShellStoreProvider></QueryClientProvider>));
    expect(container.querySelector(".personal-work-head")?.textContent).toBe(overviewText);
  } finally { await act(async () => root.unmount()); client.clear(); vi.restoreAllMocks(); }
});

it("retains a known workspace title and exact page navigation while its detail is loading", async () => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  const fetch = vi.fn<typeof globalThis.fetch>().mockImplementation(() => new Promise<Response>(() => {}));
  vi.spyOn(globalThis, "fetch").mockImplementation(createDashboardTestFetch(fetch));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } });
  client.setQueryData(queryKeys.contextDirectory("remote"), { observed_at: 1, items: [{ context_id: "opaque-owner", title: "Recorded workspace title", availability: "available", layer: "workspace", parent_context_id: null, instructions: "Recorded instructions", lifecycle: "open", revision: 1 }] });
  const container = document.createElement("div"), root = createRoot(container), navigate = vi.fn();
  try {
    await act(async () => root.render(<QueryClientProvider client={client}><WorkspaceShellStoreProvider><NoticeStoreProvider><WorkContextLayoutRoute target={{ connectionId: "remote", contextId: "opaque-owner", inferenceId: null }} page="files" onNavigate={navigate}><p>Loaded files body</p></WorkContextLayoutRoute></NoticeStoreProvider></WorkspaceShellStoreProvider></QueryClientProvider>));
    expect(container.querySelector(".personal-work-pending-head h2")?.textContent).toBe("Recorded workspace title");
    expect(container.querySelector('.personal-work-loading[aria-busy="true"] h2')?.textContent).toBe("Files");
    expect(container.querySelector('.personal-work-navigation [aria-current="page"]')?.textContent).toBe("Files");
    await act(async () => container.querySelector<HTMLButtonElement>(".personal-work-primary-tabs button")?.click());
    expect(navigate).toHaveBeenCalledWith({ connectionId: "remote", contextId: "opaque-owner", inferenceId: null }, "progress");
  } finally { await act(async () => root.unmount()); client.clear(); vi.restoreAllMocks(); }
});

it("names the pending Overview after the workspace detail has loaded", async () => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  const requests: string[] = [];
  const fetch = vi.fn<typeof globalThis.fetch>().mockImplementation(input => { requests.push(String(input)); return new Promise<Response>(() => {}); });
  vi.spyOn(globalThis, "fetch").mockImplementation(createDashboardTestFetch(fetch));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } });
  client.setQueryData(queryKeys.contextDetail("remote", "owner"), { context_id: "owner", layer: "workspace", parent_context_id: null, title: "Research", instructions: "Prepare the report", lifecycle: "open", revision: 2, cursor: "cursor", observed_at: 1, application_count: 0, responsible: null });
  const container = document.createElement("div"), root = createRoot(container), navigate = vi.fn();
  const target = { connectionId: "remote", contextId: "owner", inferenceId: null };
  try {
    await act(async () => root.render(<QueryClientProvider client={client}><WorkspaceShellStoreProvider><NoticeStoreProvider><WorkContextLayoutRoute target={target} page="progress" onNavigate={navigate}><WorkProgressRoute target={target} onNavigate={navigate} /></WorkContextLayoutRoute></NoticeStoreProvider></WorkspaceShellStoreProvider></QueryClientProvider>));
    expect(requests.filter(url => url.endsWith("/contexts/owner/progress"))).toHaveLength(1);
    expect(container.querySelector(".page-head h1")?.textContent).toBe("Research");
    expect(container.querySelector('.personal-work-loading[aria-busy="true"] h2')?.textContent).toBe("Overview");
    expect(container.querySelector(".personal-work-loading-state p")?.textContent).toBe("Loading Overview…");
    await act(async () => [...container.querySelectorAll<HTMLButtonElement>(".personal-work-navigation button")].find(button => button.textContent === "Files")?.click());
    expect(navigate).toHaveBeenCalledWith(target, "files");
  } finally { await act(async () => root.unmount()); client.clear(); vi.restoreAllMocks(); }
});

it("keeps loaded file rows under one scoped owner fault with unavailable status", async () => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  const { ContextFilesRoute } = await import("@/domains/files/ContextFilesRoute");
  const fetch = vi.fn<typeof globalThis.fetch>().mockImplementation(async () => Response.json({ detail: { code: "unavailable", detail: { context_id: "owner" }, message: "Context owner is temporarily unavailable.", request_id: "file-owner-fault" } }, { status: 503, headers: { "X-Request-ID": "file-owner-fault" } }));
  vi.spyOn(globalThis, "fetch").mockImplementation(createDashboardTestFetch(fetch));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } });
  client.setQueryData(queryKeys.contextDetail("remote", "owner"), { context_id: "owner", layer: "workspace", parent_context_id: null, title: "Research", instructions: "Prepare the report", lifecycle: "open", revision: 2, cursor: "cursor", observed_at: 1, application_count: 0, responsible: null });
  client.setQueryData(queryKeys.contextFileRoots("remote", "owner", null), { context_id: "owner", roots: [{ root: "workspace", access: "read_write" }], inference_id: null, cursor: "cursor", observed_at: 1 });
  client.setQueryData(queryKeys.contextFileTree("remote", "owner", null, "workspace", ""), { context_id: "owner", nodes: [{ name: "report.md", path: "report.md", kind: "file", size: 100, modified_at: null }], inference_id: null, cursor: "cursor", observed_at: 1 });
  const target = { connectionId: "remote", contextId: "owner", inferenceId: null };
  const container = document.createElement("div"), root = createRoot(container);
  try {
    await act(async () => root.render(<QueryClientProvider client={client}><WorkspaceShellStoreProvider><NoticeStoreProvider><WorkContextLayoutRoute target={target} page="files" onNavigate={vi.fn()}><ContextFilesRoute target={target} focus={null} onNavigate={vi.fn()} /></WorkContextLayoutRoute></NoticeStoreProvider></WorkspaceShellStoreProvider></QueryClientProvider>));
    const row = container.querySelector(".files-browser-row");
    await act(async () => { await client.refetchQueries(); });
    await vi.waitFor(() => expect(container.querySelectorAll('[role="alert"]')).toHaveLength(1), untilObserved);
    expect(container.querySelector(".files-browser-row")).toBe(row);
    expect(row?.textContent).toContain("report.md");
    expect(container.querySelector(".page-head-status")?.textContent).toBe("Unavailable");
    expect(container.querySelectorAll(".failure-note__request-id")).toHaveLength(1);
    expect(container.querySelector(".failure-note details")?.hasAttribute("open")).toBe(false);
  } finally { await act(async () => root.unmount()); client.clear(); vi.restoreAllMocks(); }
});

it("shows active page status while a sent message awaits a recorded run", async () => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  availability.connected = true;
  vi.spyOn(globalThis, "fetch").mockImplementation(() => new Promise<Response>(() => {}));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } });
  client.setQueryData(queryKeys.contextDetail("remote", "owner"), { context_id: "owner", layer: "workspace", parent_context_id: null, title: "Research", instructions: "Prepare report", lifecycle: "open", revision: 2, cursor: "cursor", observed_at: 1, application_count: 0, responsible: null });
  client.setQueryData(queryKeys.contextProgress("remote", "owner"), { context_id: "owner", observed_at: 1, cursor: "cursor", pending_requests: [], inferences: [], continuation_conditions: [], work_items: [] });
  client.setQueryData(queryKeys.contextState("remote", "owner"), { status: "idle" });
  let finish: (() => void) | undefined;
  function Composer() {
    const send = useMutation({ mutationKey: conversationSendKey("remote", "owner"), mutationFn: () => new Promise<void>(resolve => { finish = resolve; }) });
    return <button data-send onClick={() => send.mutate()}>Send</button>;
  }
  const container = document.createElement("div"), root = createRoot(container);
  try {
    await act(async () => root.render(<QueryClientProvider client={client}><WorkspaceShellStoreProvider><NoticeStoreProvider><WorkContextLayoutRoute target={{ connectionId: "remote", contextId: "owner", inferenceId: null }} page="progress" onNavigate={vi.fn()}><Composer /></WorkContextLayoutRoute></NoticeStoreProvider></WorkspaceShellStoreProvider></QueryClientProvider>));
    expect(container.querySelector('.page-head-status[data-tone="active"]')).toBeNull();
    await act(async () => container.querySelector<HTMLButtonElement>("[data-send]")?.click());
    await act(async () => { await vi.waitFor(() => expect(container.querySelector('.page-head-status[data-tone="active"]')).not.toBeNull(), untilObserved); });
    await act(async () => finish?.());
    await act(async () => { await vi.waitFor(() => expect(container.querySelector('.page-head-status[data-tone="active"]')).not.toBeNull(), untilObserved); });
  } finally { await act(async () => root.unmount()); client.clear(); vi.restoreAllMocks(); }
});

it.each([Locale.EN, Locale.ZH_CN])("adds a sub-workspace with nothing measured to the head figures without making the cost unknown, states its usage under Cost, and states the time Home states (%s)", async (locale) => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  const previousLocale = getLocale();
  setLocale(locale);
  const fetch = vi.fn<typeof globalThis.fetch>().mockImplementation(() => new Promise<Response>(() => {}));
  vi.spyOn(globalThis, "fetch").mockImplementation(createDashboardTestFetch(fetch));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } });
  client.setQueryData(queryKeys.contextDetail("remote", "owner"), { context_id: "owner", layer: "workspace", parent_context_id: null, title: "Research", instructions: "Prepare the report", lifecycle: "open", revision: 2, cursor: "cursor", observed_at: 1, application_count: 0, responsible: null });
  client.setQueryData(queryKeys.contextDirectory("remote"), { items: [{ context_id: "owner", layer: "workspace", descendant_context_ids: ["child"] }] });
  const totals = (contextId: string, figures: object) => ({ context_id: contextId, cursor: "c", observed_at: 9, created_at: 1, originating_requests: [], outcome_at: null, elapsed_seconds: 60, waiting_on_person_seconds: 0, request_count: 0, open_request_count: 0, ...figures });
  const page = (contextId: string, figures: object) => ({ context_id: contextId, title: contextId, totals: totals(contextId, figures), items: [], unattributed: totals(contextId, figures), unassigned_results: [], pending_requests: [], continuation_conditions: [] });
  client.setQueryData(queryKeys.workspaceReceipts("remote", "owner"), page("owner", { active_seconds: 30, code_run_count: 3, input_tokens: 30, output_tokens: 15, cost: 0.2, cost_basis: "billed" }));
  client.setQueryData(queryKeys.workspaceReceipts("remote", "child"), page("child", { active_seconds: 12, code_run_count: 0, input_tokens: 0, output_tokens: 0, cost: null, cost_basis: "unknown" }));
  // Home reads the same workspace's measured time, summed over its sub-workspaces.
  client.setQueryData(queryKeys.homeDirectory("remote"), { observed_at: 9, items: [{ context_id: "owner", layer: "workspace", parent_context_id: "personal", availability: "available", title: "Research", instructions: "Prepare the report", lifecycle: "open", revision: 2, descendant_context_ids: ["child"] }],
    home: [{ context_id: "owner", updated_at: 9, totals: { active_seconds: 42, code_run_count: 3, input_tokens: 30, output_tokens: 15, cost: 0.2, cost_basis: "billed", received_count: 0, answered_count: 0 }, working: false, work: null, triggers: [] }] });
  client.setQueryData(queryKeys.contextAttention("remote"), { observed_at: 9, sources: [], pending_requests: [], alerts: [], failed_inferences: [], submissions: [] });
  const container = document.createElement("div"), root = createRoot(container);
  const home = document.createElement("div"), homeRoot = createRoot(home);
  try {
    await act(async () => root.render(<QueryClientProvider client={client}><WorkspaceShellStoreProvider><NoticeStoreProvider><WorkContextLayoutRoute target={{ connectionId: "remote", contextId: "owner", inferenceId: null }} page="progress" onNavigate={vi.fn()}><p>Work list</p></WorkContextLayoutRoute></NoticeStoreProvider></WorkspaceShellStoreProvider></QueryClientProvider>));
    const figures = new Map([...container.querySelectorAll(".personal-work-head .work-figure")].map(row => [row.firstElementChild?.textContent, row.querySelector("dd")?.firstChild?.textContent]));
    expect(figures.get(t("personal.receipt.total.codeRuns"))).toBe("3");
    expect(figures.get(t("personal.receipt.total.cost"))).toBe(new Intl.NumberFormat(locale, { style: "currency", currency: "USD", minimumFractionDigits: 2 }).format(0.2));
    const head = container.querySelector(".personal-work-head .work-figures");
    expect(head?.querySelector('[data-figure="usage"]')).toBeNull();
    const usage = [...(head?.querySelectorAll('[data-figure="cost"] dd > .work-figure-usage > span') ?? [])].map(part => part.textContent);
    expect(usage).toHaveLength(2);
    for (const part of usage) expect(part).toMatch(/\d/u);
    await act(async () => homeRoot.render(<QueryClientProvider client={client}><WorkspaceShellStoreProvider><PersonalHomeRoute onNavigate={vi.fn()} /></WorkspaceShellStoreProvider></QueryClientProvider>));
    const homeTime = home.querySelector("[data-home-block=idle] .subject-row-meta")?.firstChild?.textContent;
    expect(homeTime).toBeDefined();
    expect(figures.get(t("personal.receipt.total.activeTime"))).toBe(homeTime);
  } finally { await act(async () => { root.unmount(); homeRoot.unmount(); }); client.clear(); vi.restoreAllMocks(); setLocale(previousLocale); }
});
