// @vitest-environment jsdom
import { untilObserved } from "@/__tests__/observedUpdate";
import { createDashboardTestFetch } from "@/__tests__/dashboardTestFetch";
import { act } from "react";
import { createRoot } from "react-dom/client";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { expect, it, vi } from "vitest";
import { createApiClient } from "@/infra/platform/apiClient";
import { t } from "@/infra/i18n/t";
import { CreateWorkDialog } from "./CreateWorkDialog";

it("creates one explicitly named Context with optional instructions and opens that exact work", async () => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  const requests: { path: string; method: string; body: unknown; key: string | null }[] = [];
  const fetch = vi.fn<typeof globalThis.fetch>().mockImplementation(async (input, options) => {
    requests.push({ path: new URL(String(input)).pathname, method: options?.method ?? "GET", body: JSON.parse(String(options?.body)), key: new Headers(options?.headers).get("Idempotency-Key") });
    if (requests.length === 1) return Response.json({ detail: "Temporarily unavailable" }, { status: 503 });
    return Response.json({ context_id: "created-work", layer: "workspace", parent_context_id: "personal", title: "Source review", instructions: "", lifecycle: "open", revision: 1, responsible: null, application_count: 0, cursor: "1", observed_at: 1 });
  });
  vi.spyOn(globalThis, "fetch").mockImplementation(createDashboardTestFetch(fetch));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const container = document.createElement("div"); document.body.append(container); const root = createRoot(container); const open = vi.fn(); const close = vi.fn();
  try {
    await act(async () => root.render(<QueryClientProvider client={client}><CreateWorkDialog api={createApiClient("https://work")} connectionId="remote" onCreated={open} onClose={close} /></QueryClientProvider>));
    expect(document.querySelector<HTMLButtonElement>('button[type="submit"]')?.disabled).toBe(true);
    const input = document.querySelector("input");
    if (!(input instanceof HTMLInputElement)) throw new Error("Name did not render");
    await act(async () => { Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")?.set?.call(input, " Source review "); input.dispatchEvent(new Event("input", { bubbles: true })); });
    await act(async () => document.querySelector("form")?.dispatchEvent(new Event("submit", { bubbles: true, cancelable: true })));
    await act(async () => { await vi.waitFor(() => expect(document.querySelector('[role="alert"]')?.textContent).toContain("503"), untilObserved); });
    await act(async () => document.querySelector("form")?.dispatchEvent(new Event("submit", { bubbles: true, cancelable: true })));
    await act(async () => { await vi.waitFor(() => expect(open).toHaveBeenCalledWith({ connectionId: "remote", contextId: "created-work", inferenceId: null }), untilObserved); });
    expect(requests).toHaveLength(2);
    expect(requests[1]).toEqual(requests[0]);
    expect(requests[0]).toMatchObject({ path: "/ui-api/v1/contexts", method: "POST", body: { name: "Source review", instructions: "" } });
    expect(requests[0].key).toBeTruthy(); expect(close).toHaveBeenCalledOnce();
  } finally { await act(async () => root.unmount()); container.remove(); client.clear(); vi.restoreAllMocks(); }
});

it("creates from unnamed raw instructions and reuses its intent after an uncertain response", async () => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  const requests: { body: unknown; key: string | null }[] = [];
  const rawInstructions = "  核对\n原始证据  ";
  const fetch = vi.fn<typeof globalThis.fetch>().mockImplementation(async (_input, options) => {
    requests.push({ body: JSON.parse(String(options?.body)), key: new Headers(options?.headers).get("Idempotency-Key") });
    if (requests.length === 1) throw new Error("Response lost");
    return Response.json({ context_id: "automatic-work", layer: "workspace", parent_context_id: "personal", title: "核对 原始证据", title_source: "auto", instructions: rawInstructions, lifecycle: "open", revision: 1, responsible: null, application_count: 0, cursor: "1", observed_at: 1 });
  });
  vi.spyOn(globalThis, "fetch").mockImplementation(createDashboardTestFetch(fetch));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const container = document.createElement("div"); document.body.append(container); const root = createRoot(container); const open = vi.fn(); const close = vi.fn();
  try {
    await act(async () => root.render(<QueryClientProvider client={client}><CreateWorkDialog api={createApiClient("https://work")} connectionId="remote" onCreated={open} onClose={close} /></QueryClientProvider>));
    const control = document.querySelector("textarea");
    if (!(control instanceof HTMLTextAreaElement)) throw new Error("Instructions did not render");
    await act(async () => { Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value")?.set?.call(control, rawInstructions); control.dispatchEvent(new Event("input", { bubbles: true })); });
    expect(document.querySelector<HTMLButtonElement>('button[type="submit"]')?.disabled).toBe(false);
    await act(async () => document.querySelector("form")?.dispatchEvent(new Event("submit", { bubbles: true, cancelable: true })));
    await act(async () => { await vi.waitFor(() => expect(document.querySelector('[role="alert"]')?.textContent).toContain(t("failure.connectionKind.unreachable")), untilObserved); });
    expect(control.value).toBe(rawInstructions);
    await act(async () => document.querySelector("form")?.dispatchEvent(new Event("submit", { bubbles: true, cancelable: true })));
    await act(async () => { await vi.waitFor(() => expect(open).toHaveBeenCalledWith({ connectionId: "remote", contextId: "automatic-work", inferenceId: null }), untilObserved); });
    expect(requests).toHaveLength(2);
    expect(requests[0]).toEqual({ body: { instructions: rawInstructions }, key: requests[1].key });
    expect(requests[1]).toEqual(requests[0]);
    expect(requests[0].key).toBeTruthy();
    expect(close).toHaveBeenCalledOnce();
  } finally { await act(async () => root.unmount()); container.remove(); client.clear(); vi.restoreAllMocks(); }
});

it("creates a workspace on the chosen existing folder only once one is chosen", async () => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  const creations: unknown[] = [];
  const fetch = vi.fn<typeof globalThis.fetch>().mockImplementation(async (input, options) => {
    if (String(input).includes("/filesystem/directories")) return Response.json({ current: "/srv/project", parent: "/srv", directories: [] });
    creations.push(JSON.parse(String(options?.body)));
    return Response.json({ context_id: "folder-work", layer: "workspace", parent_context_id: "personal", title: "Site", instructions: "", lifecycle: "open", revision: 1, responsible: null, application_count: 0, cursor: "1", observed_at: 1, workspace_folder: { path: "/srv/project", git_repository: false } });
  });
  vi.spyOn(globalThis, "fetch").mockImplementation(createDashboardTestFetch(fetch));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const container = document.createElement("div"); document.body.append(container); const root = createRoot(container); const open = vi.fn();
  try {
    await act(async () => root.render(<QueryClientProvider client={client}><CreateWorkDialog api={createApiClient("https://work")} connectionId="remote" onCreated={open} onClose={vi.fn()} /></QueryClientProvider>));
    const name = document.querySelector("input");
    if (!(name instanceof HTMLInputElement)) throw new Error("Name did not render");
    await act(async () => { Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")?.set?.call(name, "Site"); name.dispatchEvent(new Event("input", { bubbles: true })); });
    expect(document.querySelector(".create-work-folder")).toBeNull();
    const toggle = document.querySelector<HTMLInputElement>('input[type="checkbox"]');
    await act(async () => toggle?.click());
    expect(document.querySelector(".create-work-folder-note")).not.toBeNull();
    await vi.waitFor(async () => { await act(async () => undefined); expect(document.querySelector<HTMLButtonElement>('button[type="submit"]')?.disabled).toBe(false); }, untilObserved);
    await act(async () => document.querySelector("form")?.dispatchEvent(new Event("submit", { bubbles: true, cancelable: true })));
    await act(async () => { await vi.waitFor(() => expect(open).toHaveBeenCalledWith({ connectionId: "remote", contextId: "folder-work", inferenceId: null }), untilObserved); });
    expect(creations).toEqual([{ name: "Site", instructions: "", folder: "/srv/project" }]);
  } finally { await act(async () => root.unmount()); container.remove(); client.clear(); vi.restoreAllMocks(); }
});
