// @vitest-environment jsdom
import { untilObserved } from "@/__tests__/observedUpdate";
import { createDashboardTestFetch } from "@/__tests__/dashboardTestFetch";
import { act } from "react";
import { createRoot } from "react-dom/client";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { expect, it, vi } from "vitest";
import { WorkspaceShellStoreProvider, useWorkspaceShellStore } from "@/app/workspaceShellStore";
import { useWorkspaceStore } from "@/app/workspaceStore";
import { PersonalSearchRoute } from "./PersonalSearchRoute";
vi.mock("@/app/useConnectionApi", async () => {
  const { createApiClient } = await import("@/infra/platform/apiClient");
  return { useConnectionApi: () => ({ connectionId: "remote", api: createApiClient("https://remote.example") }) };
});
it("closes Search after a workspace message result and opens that workspace with the message in the chat column", async () => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  const target = { connectionId: "native", contextId: "body-owner", inferenceId: null };
  useWorkspaceStore.setState({ activeCenterKind: "work", selectedContextTarget: target, selectedContextPage: "progress", contextFocus: null, searchOpen: true, searchQuery: "needle" });
  window.history.replaceState(null, "", "/dashboard/?center=work&connection=native&context=body-owner&search=1&q=needle");
  const fetch = vi.fn<typeof globalThis.fetch>().mockImplementation(async (input) => {
    const url = new URL(String(input));
    if (url.pathname === "/ui-api/v1/search" && url.searchParams.get("q") === "needle") return Response.json({ query: "needle", truncated: false, incomplete: false, unavailable: [], workspaces: [], work_items: [], files: [], messages: [{ context_id: "found-owner", at: 1_700_000_000, channel_id: "exact-channel", message_id: "exact-message", excerpt: "Found the needle message", sender: "agent", sender_name: "Research notebook", conversation_title: "Research notebook" }] });
    throw new Error(`Unexpected request: ${url}`);
  });
    vi.spyOn(globalThis, "fetch").mockImplementation(createDashboardTestFetch(fetch));
  function View() { const shell = useWorkspaceShellStore(); return <><main>Original body</main><PersonalSearchRoute />{shell.conversationRequest === null ? null : <aside>{JSON.stringify(shell.conversationRequest)}</aside>}</>; }
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const container = document.createElement("div"); document.body.append(container); const root = createRoot(container);
  try {
    await act(async () => root.render(<QueryClientProvider client={client}><WorkspaceShellStoreProvider><View /></WorkspaceShellStoreProvider></QueryClientProvider>));
    await act(async () => { await vi.waitFor(() => expect([...document.querySelectorAll("button")].some((button) => button.textContent?.includes("Found the needle message"))).toBe(true), untilObserved); });
    expect(document.querySelector(".personal-search-result-meta")?.textContent).toBe("Research notebook");
    expect(document.querySelector(".personal-search-group")?.getAttribute("aria-label")).toBe("Conversations");
    expect(document.querySelector('[aria-label="Close dialog"]')).toBeNull();
    expect(document.querySelector(".search-field-clear")).toBeNull();
    expect([...document.querySelectorAll("button")].some((button) => button.textContent === "Refresh search")).toBe(false);
    await act(async () => [...document.querySelectorAll("button")].find((button) => button.textContent?.includes("Found the needle message"))?.click());
    expect(document.querySelector('[role="dialog"]')).toBeNull();
    expect(JSON.parse(container.querySelector("aside")?.textContent ?? "null")).toMatchObject({ target: { connectionId: "remote", contextId: "found-owner", inferenceId: null }, focus: { kind: "message", channelId: "exact-channel", messageId: "exact-message" } });
    expect(useWorkspaceStore.getState()).toMatchObject({ selectedContextTarget: { connectionId: "remote", contextId: "found-owner", inferenceId: null }, selectedContextPage: "progress", contextFocus: null });
    expect(new URL(window.location.href).searchParams.has("search")).toBe(false);
  } finally { await act(async () => root.unmount()); container.remove(); client.clear(); vi.restoreAllMocks(); }
});

it("shows a file's workspace, root and directory and opens its exact Files owner", async () => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  useWorkspaceStore.setState({ searchOpen: true, searchQuery: "report" });
  const fetch = vi.fn<typeof globalThis.fetch>().mockImplementation(async (input) => {
    const url = new URL(String(input));
    if (url.pathname === "/ui-api/v1/search" && url.searchParams.get("q") === "report") return Response.json({ query: "report", truncated: false, incomplete: false, unavailable: [], workspaces: [], work_items: [], messages: [], files: [{ context_id: "file-owner", at: null, name: "final-report.md", root: "agent", path: "reports/final-report.md", workspace_title: "Quarterly review", delivered_result_id: null }] });
    throw new Error(`Unexpected request: ${url}`);
  });
    vi.spyOn(globalThis, "fetch").mockImplementation(createDashboardTestFetch(fetch));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const container = document.createElement("div"); document.body.append(container); const root = createRoot(container);
  try {
    await act(async () => root.render(<QueryClientProvider client={client}><WorkspaceShellStoreProvider><PersonalSearchRoute /></WorkspaceShellStoreProvider></QueryClientProvider>));
    await act(async () => { await vi.waitFor(() => expect(document.querySelector(".personal-search-result-meta")?.textContent).toBe("Quarterly review · Agent directory · reports/"), untilObserved); });
    expect(document.querySelector(".personal-search-delivered")).toBeNull();
    await act(async () => [...document.querySelectorAll("button")].find((button) => button.textContent?.includes("final-report.md"))?.click());
    expect(useWorkspaceStore.getState().selectedContextTarget).toEqual({ connectionId: "remote", contextId: "file-owner", inferenceId: null });
    expect(useWorkspaceStore.getState().selectedContextPage).toBe("files");
    expect(useWorkspaceStore.getState().contextFocus).toEqual({ kind: "file", root: "agent", path: "reports/final-report.md" });
  } finally { await act(async () => root.unmount()); container.remove(); client.clear(); vi.restoreAllMocks(); }
});

it("distinguishes a failed search from an empty query and allows retry", async () => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  useWorkspaceStore.setState({ searchOpen: true, searchQuery: "missing" });
  let failed = true;
  const fetch = vi.fn<typeof globalThis.fetch>().mockImplementation(async (input) => {
    const url = new URL(String(input));
    if (url.pathname === "/ui-api/v1/workspaces") return Response.json({ observed_at: 1, items: [] });
    if (url.pathname === "/ui-api/v1/search") return failed ? Response.json({ detail: "Search unavailable" }, { status: 503 }) : Response.json({ query: "missing", truncated: false, incomplete: false, unavailable: [], workspaces: [], work_items: [], messages: [], files: [] });
    throw new Error(`Unexpected request: ${url}`);
  });
    vi.spyOn(globalThis, "fetch").mockImplementation(createDashboardTestFetch(fetch));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const container = document.createElement("div"); document.body.append(container); const root = createRoot(container);
  try {
    await act(async () => root.render(<QueryClientProvider client={client}><WorkspaceShellStoreProvider><PersonalSearchRoute /></WorkspaceShellStoreProvider></QueryClientProvider>));
    await act(async () => { await vi.waitFor(() => expect(document.querySelector('[role="alert"]')?.textContent).toContain("503"), untilObserved); });
    failed = false;
    await act(async () => [...document.querySelectorAll<HTMLButtonElement>("button")].find((button) => button.textContent === "Retry")?.click());
    await act(async () => { await vi.waitFor(() => expect(document.querySelector(".surface-empty-state strong")?.textContent).toBe("No matching items"), untilObserved); });
  } finally { await act(async () => root.unmount()); container.remove(); client.clear(); vi.restoreAllMocks(); }
});

it("labels an incomplete miss and refreshes only when requested", async () => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  useWorkspaceStore.setState({ searchOpen: true, searchQuery: "bounded-miss" });
  let searches = 0;
  const fetch = vi.fn<typeof globalThis.fetch>().mockImplementation(async (input) => {
    const url = new URL(String(input));
    if (url.pathname === "/ui-api/v1/workspaces") return Response.json({ observed_at: 1, items: [] });
    if (url.pathname === "/ui-api/v1/search") {
      searches += 1;
      return Response.json({ query: "bounded-miss", truncated: false, incomplete: searches === 1, unavailable: [], workspaces: [], work_items: [], messages: [], files: [] });
    }
    throw new Error(`Unexpected request: ${url}`);
  });
    vi.spyOn(globalThis, "fetch").mockImplementation(createDashboardTestFetch(fetch));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const container = document.createElement("div"); document.body.append(container); const root = createRoot(container);
  try {
    await act(async () => root.render(<QueryClientProvider client={client}><WorkspaceShellStoreProvider><PersonalSearchRoute /></WorkspaceShellStoreProvider></QueryClientProvider>));
    await act(async () => { await vi.waitFor(() => expect(document.querySelector('[role="status"]')?.textContent).toContain("Results may be missing"), untilObserved); });
    expect(document.querySelector(".surface-empty-state strong")?.textContent).toBe("No matches in the searched content");
    expect(document.querySelector('[aria-label="Close dialog"]')).toBeNull();
    expect(document.querySelector(".search-field-clear")).toBeNull();
    expect([...document.querySelectorAll("button")].some((button) => button.textContent === "Refresh search")).toBe(false);
    expect(searches).toBe(1);
    const input = document.querySelector("input");
    await act(async () => input?.dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", bubbles: true })));
    await act(async () => { await vi.waitFor(() => expect(document.querySelector(".surface-empty-state strong")?.textContent).toBe("No matching items"), untilObserved); });
    expect(searches).toBe(2);
    await act(async () => { useWorkspaceStore.setState({ searchOpen: false }); });
    await act(async () => { useWorkspaceStore.setState({ searchOpen: true }); });
    await act(async () => { await vi.waitFor(() => expect(searches).toBe(3), untilObserved); });
  } finally { await act(async () => root.unmount()); container.remove(); client.clear(); vi.restoreAllMocks(); }
});

it("shows four groups in the order received, highlights the query and reveals the rest of a group", async () => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  useWorkspaceStore.setState({ searchOpen: true, searchQuery: "hacker news" });
  const workspace = { context_id: "hn", at: 3000, title: "Hacker News front page", instructions: "Keep the Hacker News front page fresh.", work_item_count: 2 };
  const item = (id: string, title: string, at: number, phase: string) => ({ context_id: "hn", at, work_item_id: id, title, phase, workspace_title: "Hacker News front page" });
  const message = (id: string, at: number, sender: string, conversation: string | null) => ({ context_id: conversation === null ? "personal" : "hn", at, channel_id: "conversation", message_id: id, excerpt: `Message ${id} about Hacker News`, sender, sender_name: "Perdura", conversation_title: conversation });
  const fetch = vi.fn<typeof globalThis.fetch>().mockImplementation(async (input) => {
    const url = new URL(String(input));
    if (url.pathname === "/ui-api/v1/search") return Response.json({
      query: "hacker news", truncated: false, incomplete: false, unavailable: [],
      workspaces: [workspace],
      work_items: [item("refresh", "Refresh Hacker News daily", 2900, "active"), item("build", "Build the Hacker News app", 2800, "completed")],
      messages: [message("fourth", 4000, "agent", null), message("third", 3000, "person", "Hacker News front page"), message("second", 2000, "agent", "Hacker News front page"), message("first", 1000, "person", null)],
      files: [{ context_id: "hn", at: 2950, name: "hacker-news-app.zip", root: "workspace", path: "hacker-news-app.zip", workspace_title: "Hacker News front page", delivered_result_id: "delivered-app" }],
    });
    throw new Error(`Unexpected request: ${url}`);
  });
  vi.spyOn(globalThis, "fetch").mockImplementation(createDashboardTestFetch(fetch));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const container = document.createElement("div"); document.body.append(container); const root = createRoot(container);
  try {
    await act(async () => root.render(<QueryClientProvider client={client}><WorkspaceShellStoreProvider><PersonalSearchRoute /></WorkspaceShellStoreProvider></QueryClientProvider>));
    await act(async () => { await vi.waitFor(() => expect(document.querySelectorAll(".personal-search-group")).toHaveLength(4), untilObserved); });
    const groups = [...document.querySelectorAll(".personal-search-group")];
    expect(groups.map((group) => [group.getAttribute("aria-label"), group.querySelector("h3 span:last-child")?.textContent])).toEqual([["Workspaces", "1"], ["Work items", "2"], ["Conversations", "4"], ["Files", "1"]]);
    const conversation = groups[2]!;
    const excerpts = () => [...conversation.querySelectorAll(".personal-search-excerpt")].map((excerpt) => excerpt.textContent);
    expect(excerpts()).toEqual(["Message fourth about Hacker News", "Message third about Hacker News", "Message second about Hacker News"]);
    expect([...conversation.querySelectorAll(".personal-search-result-title")].map((title) => title.textContent)).toEqual(["Perdura", "You", "Perdura"]);
    expect(conversation.querySelector(".personal-search-result-meta")?.textContent).toBe("Home conversation");
    expect([...document.querySelectorAll(".personal-search-match")].every((mark) => mark.textContent?.toLowerCase() === "hacker news")).toBe(true);
    expect(groups[0]!.querySelectorAll(".personal-search-match")).toHaveLength(2);
    expect(groups[1]!.querySelector(".personal-search-result-meta")?.textContent).toBe("Hacker News front page · Active");
    expect(groups[3]!.querySelector(".personal-search-delivered")?.textContent).toBe("Delivered");
    const more = conversation.querySelector<HTMLButtonElement>(".personal-search-more");
    expect(more?.textContent).toBe("Show 1 more");
    await act(async () => more?.click());
    expect(excerpts()).toHaveLength(4);
    expect(conversation.querySelector(".personal-search-more")).toBeNull();
    const rows = [...document.querySelectorAll<HTMLElement>(".personal-search-group")[1]!.querySelectorAll<HTMLElement>(".personal-record-row")];
    expect(rows).toHaveLength(2);
    await act(async () => rows[1]!.click());
    expect(useWorkspaceStore.getState().preview).toMatchObject({ target: { connectionId: "remote", contextId: "hn", inferenceId: null }, focus: { kind: "work_item", workItemId: "build" } });
  } finally { await act(async () => root.unmount()); container.remove(); client.clear(); vi.restoreAllMocks(); }
});

it("opens a delivered file as the result its Work item delivered", async () => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  useWorkspaceStore.setState({ searchOpen: true, searchQuery: "archive" });
  const fetch = vi.fn<typeof globalThis.fetch>().mockImplementation(async (input) => {
    const url = new URL(String(input));
    if (url.pathname === "/ui-api/v1/search") return Response.json({ query: "archive", truncated: false, incomplete: false, unavailable: [], workspaces: [], work_items: [], messages: [], files: [{ context_id: "hn", at: 10, name: "archive.zip", root: "workspace", path: "archive.zip", workspace_title: null, delivered_result_id: "delivered-archive" }] });
    throw new Error(`Unexpected request: ${url}`);
  });
  vi.spyOn(globalThis, "fetch").mockImplementation(createDashboardTestFetch(fetch));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const container = document.createElement("div"); document.body.append(container); const root = createRoot(container);
  try {
    await act(async () => root.render(<QueryClientProvider client={client}><WorkspaceShellStoreProvider><PersonalSearchRoute /></WorkspaceShellStoreProvider></QueryClientProvider>));
    await act(async () => { await vi.waitFor(() => expect(document.querySelector(".personal-search-delivered")?.textContent).toBe("Delivered"), untilObserved); });
    expect(document.querySelector(".personal-search-result-meta")?.textContent).toBe("Home · Workspace");
    await act(async () => document.querySelector<HTMLButtonElement>(".personal-record-row")?.click());
    expect(useWorkspaceStore.getState().preview).toMatchObject({ target: { contextId: "hn" }, focus: { kind: "submission", submissionId: "delivered-archive" } });
  } finally { await act(async () => root.unmount()); container.remove(); client.clear(); vi.restoreAllMocks(); }
});

it("states why each unsearchable workspace could not be read", async () => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  useWorkspaceStore.setState({ searchOpen: true, searchQuery: "notes" });
  const fetch = vi.fn<typeof globalThis.fetch>().mockImplementation(async (input) => {
    const url = new URL(String(input));
    if (url.pathname === "/ui-api/v1/workspaces") return Response.json({ observed_at: 1, items: [] });
    if (url.pathname === "/ui-api/v1/search") return Response.json({
      query: "notes", truncated: false, incomplete: true, workspaces: [], work_items: [], messages: [], files: [],
      unavailable: [
        { context_id: "failed", title: "Notes", opening: false, unavailable_context_id: "failed", cause: "owner_failed", failure: "records_invalid", plugins: [] },
        { context_id: "new", title: "Drafts", opening: true, unavailable_context_id: null, cause: null, failure: null, plugins: [] },
        { context_id: "excluded", title: "Archive", opening: false, unavailable_context_id: "excluded", cause: null, failure: null, plugins: [] },
      ],
    });
    throw new Error(`Unexpected request: ${url}`);
  });
  vi.spyOn(globalThis, "fetch").mockImplementation(createDashboardTestFetch(fetch));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const container = document.createElement("div"); document.body.append(container); const root = createRoot(container);
  try {
    await act(async () => root.render(<QueryClientProvider client={client}><WorkspaceShellStoreProvider><PersonalSearchRoute /></WorkspaceShellStoreProvider></QueryClientProvider>));
    await act(async () => { await vi.waitFor(() => expect(document.querySelectorAll(".context-unavailable-cause")).toHaveLength(3), untilObserved); });
    const causes = [...document.querySelectorAll(".context-unavailable-cause")].map(node => node.textContent ?? "");
    expect(causes[0]).toContain("its stored records did not pass validation");
    expect(causes[1]).toBe("Drafts is still being created, so it was not searched.");
    expect(causes[2]).toBe("Archive cannot be read right now, so it was not searched.");
    expect(document.body.textContent).toContain("3 workspaces could not be searched.");
  } finally { await act(async () => root.unmount()); container.remove(); client.clear(); vi.restoreAllMocks(); }
});
