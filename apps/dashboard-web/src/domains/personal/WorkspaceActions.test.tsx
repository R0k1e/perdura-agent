import { untilObserved } from "@/__tests__/observedUpdate";
import { createDashboardTestFetch } from "@/__tests__/dashboardTestFetch";
import { NoticeStoreProvider } from "@/app/noticeStore";
// @vitest-environment jsdom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, expect, it, vi } from "vitest";
import { readWorkDirectoryPreferences } from "@/app/workDirectoryPreferences";
import { WorkspaceActions } from "./WorkspaceActions";
import { WorkspaceActionMenu } from "./WorkspaceActionMenu";
import { PersonalSidebar } from "./PersonalSidebar";
import { WorkspaceShellStoreProvider } from "@/app/workspaceShellStore";
import { DialogLayer } from "@/shell/DialogLayer";
import { useWorkspaceStore } from "@/app/workspaceStore";
import { useContextDirectoryQuery } from "./contextQueries";
import { createApiClient } from "@/infra/platform/apiClient";
import { t } from "@/infra/i18n/t";

vi.mock("@/app/useConnectionApi", async () => {
  const { createApiClient } = await import("@/infra/platform/apiClient");
  const api = createApiClient("https://workspace.example");
  return { useConnectionApi: () => ({ api, connectionLabel: "Research server" }) };
});
const openPersonalPage = vi.hoisted(() => vi.fn());
vi.mock("@/app/useWorkspaceNavigation", () => ({ useWorkspaceNavigation: () => ({ openPersonalPage }) }));
afterEach(() => { vi.unstubAllGlobals(); openPersonalPage.mockClear(); useWorkspaceStore.setState({ selectedContextTarget: null, activeCenterKind: "home" }); });
const target = { connectionId: "remote", contextId: "owner", inferenceId: null };

it("offers the same named actions from a sidebar row by right click and keyboard", async () => {
  class ResizeObserverStub { observe() {} unobserve() {} disconnect() {} }
  vi.stubGlobal("ResizeObserver", ResizeObserverStub);
  vi.stubGlobal("fetch", createDashboardTestFetch(vi.fn(async () => Response.json(detail("owner", 4)))));
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  const client = new QueryClient();
  const container = document.body.appendChild(document.createElement("div"));
  const root = createRoot(container);
  const entry = { ...detail("owner", 4), title: "Research", layer: "workspace", lifecycle: "open", availability: "available", waits_only_for_reply: false } as const;
  try {
    await act(async () => root.render(<QueryClientProvider client={client}><WorkspaceShellStoreProvider><NoticeStoreProvider>
      <PersonalSidebar brand="Perdura" brandAction={null} active="home" activeTarget={null}
        labels={{ search: "Search", home: "Home", work: "Work", settings: "Settings" }} pinnedLabel="Pinned" pins={[]}
        entries={[entry]} connectionId="remote" onNavigate={vi.fn()} onOpenWork={vi.fn()} footer={null} />
    </NoticeStoreProvider></WorkspaceShellStoreProvider></QueryClientProvider>));
    const row = container.querySelector<HTMLButtonElement>('button[aria-label^="Research"]')!;
    const key = (value: string, shiftKey = false) => act(async () => {
      document.activeElement?.dispatchEvent(new KeyboardEvent("keydown", { key: value, shiftKey, bubbles: true }));
    });
    const checkMenu = async () => {
      const menu = document.querySelector('[role="menu"][aria-label="Work actions"]')!;
      const items = [...menu.querySelectorAll<HTMLButtonElement>('[role="menuitem"]')];
      expect(items.map(item => item.getAttribute("aria-label") ?? item.textContent)).toEqual(["Pin", "Archive"]);
      await observe(() => expect(items[1].disabled).toBe(false));
      expect(document.activeElement).toBe(items[0]);
      await key("Escape");
      expect(document.activeElement).toBe(row);
    };
    await act(async () => row.dispatchEvent(new MouseEvent("contextmenu", { bubbles: true, button: 2 })));
    await checkMenu();
    await key("F10", true);
    await checkMenu();
  } finally { await act(async () => root.unmount()); container.remove(); client.clear(); }
});

it("moves keyboard focus through workspace menu actions and returns Escape to its opener", async () => {
  class ResizeObserverStub { observe() {} unobserve() {} disconnect() {} }
  vi.stubGlobal("ResizeObserver", ResizeObserverStub);
  vi.stubGlobal("fetch", createDashboardTestFetch(vi.fn(async () => Response.json(detail("owner", 4)))));
  const view = await mount(undefined, "Research notes", true);
  const trigger = view.container.querySelector<HTMLButtonElement>('[aria-label="Work actions"]')!;
  const key = async (value: string, shiftKey = false) => act(async () => { document.activeElement?.dispatchEvent(new KeyboardEvent("keydown", { key: value, shiftKey, bubbles: true })); });
  try {
    trigger.focus();
    await key("F10", true);
    const items = [...document.querySelectorAll<HTMLButtonElement>('[role="menuitem"]')];
    await observe(() => expect(document.activeElement).toBe(items[0]));
    await key("ArrowDown"); expect(document.activeElement).toBe(items[1]);
    await key("ArrowUp"); expect(document.activeElement).toBe(items[0]);
    await key("End"); expect(document.activeElement).toBe(items[1]);
    await key("Home"); expect(document.activeElement).toBe(items[0]);
    await key("Escape");
    expect(document.querySelector('[role="menu"]')).toBeNull();
    expect(document.activeElement).toBe(trigger);
    await key("F10", true);
    await key("Tab");
    expect(document.querySelector('[role="menu"]')).toBeNull();
    await view.click("Work actions");
    const outside = document.createElement("button"); document.body.append(outside);
    await act(async () => { outside.focus(); outside.dispatchEvent(new MouseEvent("pointerdown", { bubbles: true })); });
    expect(document.activeElement).toBe(outside);
    expect(document.querySelector('[role="menu"]')).toBeNull();
    outside.remove();
  } finally { await view.close(); }
});

it("keeps an unavailable menu focusable until its actions become enabled", async () => {
  class ResizeObserverStub { observe() {} unobserve() {} disconnect() {} }
  vi.stubGlobal("ResizeObserver", ResizeObserverStub);
  let finishRead!: (response: Response) => void;
  vi.stubGlobal("fetch", createDashboardTestFetch(vi.fn(() => new Promise<Response>(resolve => { finishRead = resolve; }))));
  const view = await mount(undefined, "Research notes", true);
  try {
    await view.render("owner", "closed");
    await view.click("Work actions");
    const menu = document.querySelector('[role="menu"]')!;
    expect(document.activeElement).toBe(menu.firstElementChild);
    await act(async () => finishRead(Response.json(detail("owner", 4, "closed"))));
    await observe(() => expect(menu.querySelector<HTMLButtonElement>('[role="menuitem"]')?.disabled).toBe(false));
    await act(async () => document.activeElement?.dispatchEvent(new KeyboardEvent("keydown", { key: "ArrowDown", bubbles: true })));
    expect(document.activeElement).toBe(menu.querySelector('[role="menuitem"]'));
    await act(async () => document.activeElement?.dispatchEvent(new KeyboardEvent("keydown", { key: "ArrowUp", bubbles: true })));
    expect(document.activeElement).toBe(menu.querySelectorAll('[role="menuitem"]')[1]);
  } finally { await view.close(); }
});

it("asks for a workspace only once its menu is opened", async () => {
  class ResizeObserverStub { observe() {} unobserve() {} disconnect() {} }
  vi.stubGlobal("ResizeObserver", ResizeObserverStub);
  const read = vi.fn(async () => Response.json(detail("owner", 4)));
  vi.stubGlobal("fetch", createDashboardTestFetch(read));
  const view = await mount(undefined, "Research notes", true);
  try {
    await view.render("second");
    expect(read).not.toHaveBeenCalled();
    await view.click("Work actions");
    await observe(() => expect(document.querySelector<HTMLButtonElement>('[aria-label="Archive"]')?.disabled).toBe(false));
    expect(read).toHaveBeenCalledOnce();
  } finally { await view.close(); }
});

it("dismisses management menus on outside press and Escape while keeping archive review alive", async () => {
  class ResizeObserverStub { observe() {} unobserve() {} disconnect() {} }
  vi.stubGlobal("ResizeObserver", ResizeObserverStub);
  vi.stubGlobal("fetch", createDashboardTestFetch(vi.fn(async () => Response.json(detail("owner", 4)))));
  const view = await mount(undefined, "Research notes", true);
  const open = async () => { await view.click("Work actions"); await observe(() => expect(document.querySelector('[role="menu"]')).not.toBeNull()); };
  try {
    await open();
    expect(document.querySelectorAll('[role="menu"] [role="menuitem"]')).toHaveLength(2);
    await act(async () => document.body.dispatchEvent(new MouseEvent("pointerdown", { bubbles: true })));
    await observe(() => expect(document.querySelector('[role="menu"]')).toBeNull());
    await open();
    await act(async () => document.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true })));
    await observe(() => expect(document.querySelector('[role="menu"]')).toBeNull());
    await open();
    await act(async () => document.querySelector<HTMLButtonElement>('[aria-label="Archive"]')?.click());
    expect(document.querySelector('[role="menu"]')).toBeNull();
    expect(document.querySelector('[role="dialog"]')?.textContent).toContain("Archive workspace");
    const reviewBody = document.querySelector('[role="dialog"] p');
    expect(reviewBody).not.toBeNull();
    await act(async () => reviewBody?.dispatchEvent(new KeyboardEvent("keydown", { key: "F10", shiftKey: true, bubbles: true })));
    expect(document.querySelector('[role="menu"]')).toBeNull();
    await act(async () => reviewBody?.dispatchEvent(new MouseEvent("contextmenu", { bubbles: true })));
    expect(document.querySelector('[role="menu"]')).toBeNull();
    expect(document.querySelector('[role="dialog"]')?.textContent).toContain("Archive workspace");
    await view.click("Cancel");
    expect(document.querySelector('[role="dialog"]')).toBeNull();
  } finally { await view.close(); }
});
const detail = (contextId: string, revision: number, lifecycle = "open") => ({ context_id: contextId, layer: "workspace", parent_context_id: null, title: contextId, instructions: "Keep the material", lifecycle, revision, cursor: String(revision), observed_at: 1, application_count: 0, responsible: null });
async function observe(check: () => void) { await act(async () => { await vi.waitFor(check, untilObserved); }); }
async function mount(onAction?: () => void, workspaceTitle: string | null = "Research notes", menu = false) {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const container = document.createElement("div"); document.body.append(container);
  const root = createRoot(container);
  const render = async (contextId = "owner", lifecycle = "open", present = true) => { await act(async () => root.render(<QueryClientProvider client={client}><WorkspaceShellStoreProvider><NoticeStoreProvider>{present ? menu ? <WorkspaceActionMenu target={{ ...target, contextId }} title={workspaceTitle} lifecycle={lifecycle} /> : <WorkspaceActions renderActions={(actions) => actions} target={{ ...target, contextId }} title={workspaceTitle} lifecycle={lifecycle} onAction={onAction} /> : <p>Another page</p>}<DialogLayer /></NoticeStoreProvider></WorkspaceShellStoreProvider></QueryClientProvider>)); };
  const click = async (label: string) => { await act(async () => { const button = [...container.querySelectorAll<HTMLButtonElement>("button")].find(node => node.getAttribute("aria-label") === label || node.textContent === label); if (button === undefined) throw new Error(`Missing action ${label}`); button.click(); }); };
  await render();
  return { container, render, click, close: async () => { await act(async () => root.unmount()); container.remove(); client.clear(); } };
}

it("retries an uncertain archive with its original revision and intent, then restores through the existing API", async () => {
  let revision = 7, lifecycle = "open";
  const writes: { path: string; key: string | null; body: unknown }[] = [];
  vi.stubGlobal("fetch", createDashboardTestFetch(vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const path = new URL(String(input)).pathname;
    if (init?.method === "POST") {
      writes.push({ path, key: new Headers(init.headers).get("Idempotency-Key"), body: JSON.parse(String(init.body)) });
      if (writes.length === 1) throw new Error("Response lost");
      revision++; lifecycle = path.endsWith(":archive") ? "closed" : "open";
      return Response.json({ workspace_id: "owner", lifecycle, revision, cursor: String(revision) });
    }
    return Response.json(detail("owner", revision, lifecycle));
  })));
  const view = await mount();
  const pins = [{ connectionId: "remote", contextId: "owner" }];
  window.localStorage.setItem("perdura.personal.work-pins", JSON.stringify({ version: 1, pins }));
  await act(async () => window.dispatchEvent(new StorageEvent("storage", { key: "perdura.personal.work-pins" })));
  try {
    await observe(() => expect(view.container.querySelector<HTMLButtonElement>('[aria-label="Archive"]')?.disabled).toBe(false));
    await view.click("Archive"); await view.click("Archive workspace");
    await observe(() => expect(view.container.querySelector('[role="dialog"] [role="alert"]')).not.toBeNull());
    await view.click("Archive workspace");
    await observe(() => expect(writes).toHaveLength(2));
    expect(writes[0]).toEqual({ path: "/ui-api/v1/workspaces/owner:archive", key: expect.any(String), body: { expected_revision: 7 } });
    expect(writes[1]).toEqual(writes[0]);
    await observe(() => expect(view.container.querySelector('[role="dialog"]')).toBeNull());
    await observe(() => expect([...view.container.querySelectorAll("button")].some(button => button.textContent === "Restore")).toBe(true));
    await view.click("Restore");
    await observe(() => expect(writes).toHaveLength(3));
    expect(readWorkDirectoryPreferences(window.localStorage).pins).toEqual(pins);
    expect(writes[2]).toEqual({ path: "/ui-api/v1/workspaces/owner:restore", key: expect.any(String), body: { expected_revision: 8 } });
  } finally { await view.close(); window.localStorage.clear(); window.dispatchEvent(new StorageEvent("storage", { key: null })); }
});

it("retains the exact backup receipt after its workspace card disappears", async () => {
  vi.stubGlobal("fetch", createDashboardTestFetch(vi.fn(async (_input: RequestInfo | URL, init?: RequestInit) => init?.method === "POST"
    ? Response.json({ workspace_id: "owner", deleted_context_ids: ["owner"], phase: "deleted", backup_location: "/private/recovery/selected-complete-attempt" })
    : Response.json({ detail: { code: "unavailable", detail: { context_id: "owner" }, message: "Context owner unavailable", request_id: "receipt-owner" } }, { status: 503 }))));
  const view = await mount();
  try {
    useWorkspaceStore.setState({ activeCenterKind: "work", selectedContextTarget: target });
    await observe(() => expect([...view.container.querySelectorAll("button")].some(button => button.textContent === "Back up and remove damaged workspace")).toBe(true));
    await view.click("Back up and remove damaged workspace"); await view.click("Back up and permanently remove");
    await observe(() => expect(document.querySelector('[role="dialog"]')?.textContent).toContain("/private/recovery/selected-complete-attempt"));
    await view.render("other", "open", false);
    expect(document.querySelector('[role="dialog"]')?.textContent).toContain("/private/recovery/selected-complete-attempt");
    await observe(() => expect(openPersonalPage).toHaveBeenCalledOnce());
    useWorkspaceStore.setState({ activeCenterKind: "work", selectedContextTarget: { ...target, contextId: "third" } });
    await view.click("Done");
    expect(openPersonalPage).toHaveBeenCalledOnce();
    expect(useWorkspaceStore.getState().selectedContextTarget?.contextId).toBe("third");
  } finally { await view.close(); }
});

it("retains late concurrent receipts in order without moving the new body or reusing copy feedback", async () => {
  const pending = new Map<string, (response: Response) => void>();
  const writeText = vi.fn().mockRejectedValueOnce(new Error("Clipboard denied")).mockResolvedValue(undefined);
  Object.defineProperty(navigator, "clipboard", { configurable: true, value: { writeText } });
  vi.stubGlobal("fetch", createDashboardTestFetch(vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const path = new URL(String(input)).pathname;
    if (init?.method === "POST") return new Promise<Response>(resolve => pending.set(path, resolve));
    return Response.json({ detail: { code: "unavailable", detail: { context_id: path.split("/").at(-1) }, message: "Context owner unavailable", request_id: "pending-receipts" } }, { status: 503 });
  })));
  const view = await mount();
  const start = async () => { await observe(() => expect([...view.container.querySelectorAll("button")].some(button => button.textContent === "Back up and remove damaged workspace")).toBe(true)); await view.click("Back up and remove damaged workspace"); await view.click("Back up and permanently remove"); };
  try {
    await start(); await view.render("second", "unavailable"); await start();
    await view.render("third", "open", false);
    useWorkspaceStore.setState({ activeCenterKind: "work", selectedContextTarget: { ...target, contextId: "third" } });
    for (const owner of ["owner", "second"]) {
      await act(async () => pending.get(`/ui-api/v1/workspaces/${owner}:delete-damaged`)?.(Response.json({ workspace_id: owner, deleted_context_ids: [owner], phase: "deleted", backup_location: `/private/${owner}/complete-attempt` })));
      await observe(() => expect(document.querySelector('[role="dialog"]')).not.toBeNull());
    }
    expect(document.querySelector('[role="dialog"] code')?.textContent).toBe("/private/owner/complete-attempt");
    expect(document.querySelector('[role="dialog"]')?.textContent).toContain("Connection: Research server");
    await view.click("Copy backup location"); await observe(() => expect(document.querySelector('[role="status"]')?.textContent).toContain("Copy failed"));
    await view.click("Copy backup location"); await observe(() => expect(writeText).toHaveBeenLastCalledWith("/private/owner/complete-attempt"));
    await act(async () => document.querySelector('[role="dialog"]')?.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true })));
    expect(document.querySelector('[role="dialog"] code')?.textContent).toBe("/private/owner/complete-attempt");
    await view.click("Done");
    expect(document.querySelector('[role="dialog"] code')?.textContent).toBe("/private/second/complete-attempt");
    expect([...document.querySelectorAll("button")].some(button => button.textContent === "Copy backup location")).toBe(true);
    await view.click("Copy backup location"); await observe(() => expect(writeText).toHaveBeenLastCalledWith("/private/second/complete-attempt"));
    await view.click("Done"); expect(document.querySelector('[role="dialog"]')).toBeNull();
    expect(openPersonalPage).not.toHaveBeenCalled();
    expect(useWorkspaceStore.getState().selectedContextTarget?.contextId).toBe("third");
  } finally { await view.close(); }
});

it("keeps the receipt mounted when canonical directory refetch removes the deleted card", async () => {
  let deleted = false;
  let directoryReads = 0;
  vi.stubGlobal("fetch", createDashboardTestFetch(vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const path = new URL(String(input)).pathname;
    if (init?.method === "POST") { deleted = true; return Response.json({ workspace_id: "owner", deleted_context_ids: ["owner"], phase: "deleted", backup_location: "/private/exact-selected-attempt" }); }
    if (path === "/ui-api/v1/workspaces") { directoryReads++; return Response.json({ observed_at: 1, items: deleted ? [] : [{ context_id: "owner", layer: "workspace", parent_context_id: "personal", title: null, instructions: null, lifecycle: null, revision: null, availability: "unavailable", unavailable_reason: "writer quarantined" }] }); }
    return Response.json({ detail: { code: "unavailable", detail: { context_id: "owner" }, message: "Context owner unavailable", request_id: "directory-delete" } }, { status: 503 });
  })));
  const api = createApiClient("https://workspace.example");
  function Directory() { const query = useContextDirectoryQuery(api, "remote"); return <>{query.data?.items.map(item => <section data-owner={item.context_id} key={item.context_id}><WorkspaceActions renderActions={(actions) => actions} target={{ ...target, contextId: item.context_id }} title={item.title} lifecycle={item.lifecycle ?? "unavailable"} /></section>)}</>; }
  const container = document.createElement("div"); document.body.append(container);
  const root = createRoot(container); const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const click = async (text: string) => { await act(async () => [...container.querySelectorAll<HTMLButtonElement>("button")].find(button => button.textContent === text)?.click()); };
  try {
    await act(async () => root.render(<QueryClientProvider client={client}><WorkspaceShellStoreProvider><NoticeStoreProvider><Directory /><DialogLayer /></NoticeStoreProvider></WorkspaceShellStoreProvider></QueryClientProvider>));
    await observe(() => expect([...container.querySelectorAll("button")].some(button => button.textContent === "Back up and remove damaged workspace")).toBe(true));
    await click("Back up and remove damaged workspace"); await click("Back up and permanently remove");
    await observe(() => expect(container.querySelector("[data-owner]")).toBeNull());
    expect(directoryReads).toBeGreaterThanOrEqual(2);
    expect(document.querySelector('[role="dialog"] code')?.textContent).toBe("/private/exact-selected-attempt");
  } finally { await act(async () => root.unmount()); container.remove(); client.clear(); }
});

it("keeps an outstanding archive bound to its original owner across navigation", async () => {
  let settle: ((response: Response) => void) | undefined;
  const writes: string[] = [];
  vi.stubGlobal("fetch", createDashboardTestFetch(vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const path = new URL(String(input)).pathname;
    if (init?.method === "POST") { writes.push(path); return new Promise<Response>(resolve => { settle = resolve; }); }
    return Response.json(detail(path.split("/").at(-1) ?? "owner", 3));
  })));
  const view = await mount();
  try {
    await observe(() => expect(view.container.querySelector<HTMLButtonElement>('[aria-label="Archive"]')?.disabled).toBe(false));
    await view.click("Archive"); await view.click("Archive workspace");
    await observe(() => expect(settle).toBeDefined());
    await view.render("other");
    await act(async () => settle?.(Response.json({ workspace_id: "owner", lifecycle: "closed", revision: 4, cursor: "4" })));
    expect(writes).toEqual(["/ui-api/v1/workspaces/owner:archive"]);
    await observe(() => expect(view.container.querySelector<HTMLButtonElement>('[aria-label="Archive"]')?.disabled).toBe(false));
    expect(view.container.querySelector('[role="dialog"]')).toBeNull();
  } finally { await view.close(); }
});

it("keeps a failed restore visible and closes its menu only after success", async () => {
  let attempts = 0;
  const onAction = vi.fn();
  vi.stubGlobal("fetch", createDashboardTestFetch(vi.fn(async (_input: RequestInfo | URL, init?: RequestInit) => {
    if (init?.method === "POST") {
      if (++attempts === 1) throw new Error("Response lost");
      return Response.json({ workspace_id: "owner", lifecycle: "open", revision: 5, cursor: "5" });
    }
    return Response.json(detail("owner", 4, "closed"));
  })));
  const view = await mount(onAction);
  try {
    await observe(() => expect([...view.container.querySelectorAll("button")].some(button => button.textContent === "Restore")).toBe(true));
    await view.click("Restore");
    await observe(() => expect(view.container.querySelector('[role="alert"]')).not.toBeNull());
    expect(onAction).toHaveBeenCalledTimes(0);
    await view.click("Restore");
    await observe(() => expect(onAction).toHaveBeenCalledOnce());
  } finally { await view.close(); }
});


it("removes only confirmed permanently deleted identities from persisted pins", async () => {
  const pins = [{ connectionId: "remote", contextId: "owner" }, { connectionId: "remote", contextId: "child" }, { connectionId: "other", contextId: "owner" }, { connectionId: "remote", contextId: "unavailable" }];
  window.localStorage.setItem("perdura.personal.work-pins", JSON.stringify({ version: 1, pins }));
  window.dispatchEvent(new StorageEvent("storage", { key: "perdura.personal.work-pins" }));
  let attempts = 0;
  vi.stubGlobal("fetch", createDashboardTestFetch(vi.fn(async (_input: RequestInfo | URL, init?: RequestInit) => {
    if (init?.method === "POST") {
      if (++attempts === 1) throw new Error("Response lost");
      return Response.json({ workspace_id: "owner", deleted_context_ids: ["owner", "child"] });
    }
    return Response.json(detail("owner", 4, "closed"));
  })));
  const view = await mount();
  await act(async () => window.dispatchEvent(new StorageEvent("storage", { key: "perdura.personal.work-pins" })));
  try {
    await observe(() => expect(view.container.querySelector<HTMLButtonElement>('[aria-label="Delete"]')?.disabled).toBe(false));
    await view.click("Delete"); await view.click("Delete permanently");
    await observe(() => expect(view.container.querySelector('[role="dialog"] [role="alert"]')).not.toBeNull());
    expect(readWorkDirectoryPreferences(window.localStorage).pins).toEqual(pins);
    await view.click("Delete permanently");
    await observe(() => expect(readWorkDirectoryPreferences(window.localStorage).pins).toEqual(pins.slice(2)));
  } finally { await view.close(); window.localStorage.clear(); window.dispatchEvent(new StorageEvent("storage", { key: null })); }
});

it("requires a damaged-workspace review and keeps its retained backup location visible", async () => {
  const writeText = vi.fn().mockRejectedValueOnce(new Error("Clipboard denied")).mockResolvedValue(undefined);
  Object.defineProperty(navigator, "clipboard", { configurable: true, value: { writeText } });
  const writes: { path: string; body: unknown }[] = [];
  vi.stubGlobal("fetch", createDashboardTestFetch(vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const path = new URL(String(input)).pathname;
    if (init?.method === "POST") {
      writes.push({ path, body: JSON.parse(String(init.body)) });
      return Response.json({ workspace_id: "owner", deleted_context_ids: ["owner"], phase: "deleted", backup_location: "/private/recovery/workspace" });
    }
    return Response.json({ detail: { code: "unavailable", detail: { context_id: "owner" }, message: "Context owner unavailable", request_id: "damaged-owner" } }, { status: 503 });
  })));
  const view = await mount();
  try {
    await observe(() => expect([...view.container.querySelectorAll("button")].some(button => button.textContent === "Back up and remove damaged workspace")).toBe(true));
    await view.click("Back up and remove damaged workspace");
    expect(writes).toEqual([]);
    expect(document.querySelector('[role="dialog"]')?.textContent).toContain("Research notes");
    await view.click("Back up and permanently remove");
    await observe(() => expect(writes).toEqual([{ path: "/ui-api/v1/workspaces/owner:delete-damaged", body: { confirmed_workspace_id: "owner", acknowledge_retained_private_backup: true } }]));
    await observe(() => expect(document.querySelector('[role="dialog"]')?.textContent).toContain("/private/recovery/workspace"));
    await view.click("Copy backup location");
    await observe(() => expect(document.querySelector('[role="dialog"] [role="status"]')?.textContent).toContain("Copy failed"));
    await view.click("Copy backup location");
    await observe(() => expect(writeText).toHaveBeenLastCalledWith("/private/recovery/workspace"));
    await observe(() => expect([...document.querySelectorAll("button")].some(button => button.textContent === "Backup location copied")).toBe(true));
    await view.click("Done");
    expect(document.querySelector('[role="dialog"]')).toBeNull();
  } finally { await view.close(); }
});

it("identifies only the selected unnamed workspace before authorizing destructive removal", async () => {
  const owner = "selected-unnamed-workspace-".repeat(3);
  const writes: { path: string; body: unknown }[] = [];
  const writeText = vi.fn().mockResolvedValue(undefined);
  Object.defineProperty(navigator, "clipboard", { configurable: true, value: { writeText } });
  vi.stubGlobal("fetch", createDashboardTestFetch(vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const path = new URL(String(input)).pathname;
    if (init?.method === "POST") {
      writes.push({ path, body: JSON.parse(String(init.body)) });
      return Response.json({ workspace_id: owner, deleted_context_ids: [owner], phase: "deleted", backup_location: "/private/recovery/selected-workspace" });
    }
    return Response.json({ detail: { code: "unavailable", detail: { context_id: path.split("/").at(-1) }, message: "Context owner unavailable", request_id: "unnamed-owner" } }, { status: 503 });
  })));
  const view = await mount(undefined, null);
  try {
    await view.render(owner, "unavailable");
    await observe(() => expect([...view.container.querySelectorAll("button")].some(button => button.textContent === "Back up and remove damaged workspace")).toBe(true));
    await view.click("Back up and remove damaged workspace");
    const dialog = document.querySelector('[role="dialog"]');
    expect(dialog?.querySelector("h2")?.textContent).toBe('Back up and remove “Workspace with unavailable name”?');
    expect(dialog?.querySelector("code")?.textContent).toBe(owner);
    expect(dialog?.textContent).toContain("Selected workspace ID (technical identifier)");
    expect(dialog?.textContent).toContain("Connection: Research server");
    expect(writes).toEqual([]);
    await view.click("Copy workspace ID");
    await observe(() => expect(writeText).toHaveBeenCalledWith(owner));
    await view.click("Back up and permanently remove");
    await observe(() => expect(writes).toEqual([{ path: `/ui-api/v1/workspaces/${owner}:delete-damaged`, body: { confirmed_workspace_id: owner, acknowledge_retained_private_backup: true } }]));
  } finally { await view.close(); }
});

it("says a workspace on an existing folder keeps that folder when deleted", async () => {
  vi.stubGlobal("fetch", createDashboardTestFetch(vi.fn(async () => Response.json({ ...detail("owner", 4, "closed"), workspace_folder: { path: "/srv/site", git_repository: true } }))));
  const view = await mount();
  try {
    await observe(() => expect(view.container.querySelector<HTMLButtonElement>('[aria-label="Delete"]')?.disabled).toBe(false));
    await view.click("Delete");
    await observe(() => expect(document.querySelector('[role="dialog"]')?.textContent).toContain(t("personal.deleteWorkspaceFolderKept", { path: "/srv/site" })));
  } finally { await view.close(); }
});
