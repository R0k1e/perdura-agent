// @vitest-environment jsdom
import { untilObserved } from "@/__tests__/observedUpdate";
import { createDashboardTestFetch } from "@/__tests__/dashboardTestFetch";
import { act, useRef, useState } from "react";
import { createRoot } from "react-dom/client";
import { QueryClient, QueryClientProvider, useQuery } from "@tanstack/react-query";
import { afterEach, expect, it, vi } from "vitest";
import { createApiClient } from "@/infra/platform/apiClient";
import { dashboardContextUiApiV1ContextsContextIdGet } from "@/generated/ui/client";

import { DashboardContextDetailView } from "@/generated/ui/schemas";
import type { DashboardContextDetailViewOutput } from "@/generated/ui/schemas";
import { t } from "@/infra/i18n/t";
import { queryKeys } from "@/infra/query/keys";
import { WorkMetadataDialog, WorkMetadataText } from "./WorkMetadataEditor";

afterEach(() => { vi.unstubAllGlobals(); document.body.innerHTML = ""; });

const api = createApiClient("https://remote.example");
const target = { connectionId: "remote", contextId: "owner", inferenceId: null } as const;
const OPEN_EDITOR = "open-editor";

/** The head's menu opens the dialog and receives focus back; this button stands in for it. */
function EditableMetadata({ document, field, heading }: { document: DashboardContextDetailViewOutput; field: "title" | "instructions"; heading?: boolean }) {
  const [open, setOpen] = useState(false);
  const trigger = useRef<HTMLButtonElement>(null);
  return <>
    <button type="button" data-testid={OPEN_EDITOR} ref={trigger} onClick={() => setOpen(true)}>Open editor</button>
    <WorkMetadataText text={document[field]} field={field} heading={heading} />
    {open ? <WorkMetadataDialog api={api} target={target} document={document} field={field} onClose={() => setOpen(false)} returnFocusRef={trigger} /> : null}
  </>;
}
const detail = DashboardContextDetailView.parse({ context_id: "owner", layer: "workspace", parent_context_id: null, title: "Research", instructions: "Prepare report", lifecycle: "open", revision: 7, cursor: "cursor", observed_at: 1, application_count: 0, responsible: null });
const opener = (container: HTMLElement) => container.querySelector<HTMLButtonElement>(`[data-testid="${OPEN_EDITOR}"]`)!;
const dialogForm = () => document.querySelector("form");
const dialogControl = () => document.querySelector<HTMLInputElement | HTMLTextAreaElement>("form input, form textarea")!;
const saveButton = () => document.querySelector<HTMLButtonElement>('[role="dialog"] .btn--primary')!;
const cancelButton = () => [...document.querySelectorAll<HTMLButtonElement>('[role="dialog"] button')].find((button) => button.textContent === t("personal.cancelEdit"))!;
const submit = () => act(async () => dialogForm()?.dispatchEvent(new Event("submit", { bubbles: true, cancelable: true })));

async function change(control: HTMLInputElement | HTMLTextAreaElement, value: string) {
  const prototype = control instanceof HTMLTextAreaElement ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
  Object.getOwnPropertyDescriptor(prototype, "value")?.set?.call(control, value);
  await act(async () => control.dispatchEvent(new Event("input", { bubbles: true })));
}

it("shows the instructions as text and mounts the dialog only once it is opened", async () => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  const client = new QueryClient(); const container = document.createElement("div"); document.body.append(container); const root = createRoot(container);
  await act(async () => root.render(<QueryClientProvider client={client}><EditableMetadata document={detail} field="instructions" /></QueryClientProvider>));
  expect(container.querySelector("p")?.textContent).toBe(detail.instructions);
  expect(dialogForm()).toBeNull();
  await act(async () => opener(container).click());
  expect(dialogForm()).not.toBeNull();
  expect(dialogControl().value).toBe(detail.instructions);
  await act(async () => root.unmount()); container.remove(); client.clear();
});

it.each([{ field: "title" as const, value: "Renamed" }, { field: "instructions" as const, value: "Revised instructions" }])("patches only changed $field with its observed revision", async ({ field, value }) => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  const writes: RequestInit[] = [];
  vi.stubGlobal("fetch", createDashboardTestFetch(vi.fn(async (_input: RequestInfo | URL, init?: RequestInit) => { writes.push(init!); return Response.json({ context_id: "owner", title: field === "title" ? value : detail.title, instructions: detail.instructions, revision: 8 }); })));
  const client = new QueryClient();
  client.setQueryData(queryKeys.contextDirectory("remote"), []);

  const container = document.createElement("div"); document.body.append(container); const root = createRoot(container);
  await act(async () => root.render(<QueryClientProvider client={client}><EditableMetadata document={detail} field={field} /></QueryClientProvider>));
  expect(container.textContent).toContain(detail[field]);
  await act(async () => opener(container).click());
  expect(dialogControl().tagName).toBe(field === "title" ? "INPUT" : "TEXTAREA");
  // Nothing changed yet, so nothing can be saved.
  expect(saveButton().disabled).toBe(true);
  await change(dialogControl(), value);
  expect(saveButton().disabled).toBe(false);
  await submit();
  expect(JSON.parse(String(writes[0]?.body))).toEqual({ expected_revision: 7, [field]: value });
  expect(new Headers(writes[0]?.headers).get("Idempotency-Key")).toBeTruthy();
  expect(client.getQueryState(queryKeys.contextDirectory("remote"))?.isInvalidated).toBe(true);
  expect(dialogForm()).toBeNull();
  await act(async () => root.unmount()); container.remove(); client.clear();
});

it("blocks a blank value from being saved", async () => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  const writes: RequestInit[] = [];
  vi.stubGlobal("fetch", createDashboardTestFetch(vi.fn(async (_input: RequestInfo | URL, init?: RequestInit) => { writes.push(init!); return Response.json({}); })));
  const client = new QueryClient(); const container = document.createElement("div"); document.body.append(container); const root = createRoot(container);
  await act(async () => root.render(<QueryClientProvider client={client}><EditableMetadata document={detail} field="title" /></QueryClientProvider>));
  await act(async () => opener(container).click());
  await change(dialogControl(), "   ");
  expect(saveButton().disabled).toBe(true);
  await submit();
  expect(writes).toHaveLength(0);
  expect(dialogForm()).not.toBeNull();
  await act(async () => root.unmount()); container.remove(); client.clear();
});

it("keeps an uncertain write intent and draft across failure, stays open, and blocks a stale save until reload", async () => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  const writes: RequestInit[] = [];
  vi.stubGlobal("fetch", createDashboardTestFetch(vi.fn(async (_input: RequestInfo | URL, init?: RequestInit) => { writes.push(init!); throw new Error("Response lost"); })));
  const client = new QueryClient(); const container = document.createElement("div"); document.body.append(container); const root = createRoot(container);
  const render = (revision: number) => <QueryClientProvider client={client}><EditableMetadata document={{ ...detail, revision, title: revision === 7 ? detail.title : "Newer title" }} field="title" /></QueryClientProvider>;
  await act(async () => root.render(render(7)));
  await act(async () => opener(container).click());
  await change(dialogControl(), "Renamed");
  await submit();
  expect(dialogForm()).not.toBeNull();
  await act(async () => { await vi.waitFor(() => expect(document.querySelector('[role="dialog"] .failure-note')).not.toBeNull(), untilObserved); });
  await submit();
  expect(writes).toHaveLength(2);
  expect(new Headers(writes[0]?.headers).get("Idempotency-Key")).toBe(new Headers(writes[1]?.headers).get("Idempotency-Key"));
  await act(async () => root.render(render(8)));
  expect(dialogControl().value).toBe("Renamed");
  expect(saveButton().disabled).toBe(true);
  await submit(); expect(writes).toHaveLength(2);
  const reload = [...document.querySelectorAll<HTMLButtonElement>('[role="dialog"] button')].find((button) => button.textContent === t("personal.reloadWork"));
  await act(async () => reload?.click());
  expect(dialogControl().value).toBe("Newer title");
  await act(async () => root.unmount()); container.remove(); client.clear();
});

it("refreshes canonical metadata after a real conflict while retaining the draft until cancel", async () => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  const latest = { ...detail, title: "Server title", instructions: "Server instructions", revision: 8 };
  let reads = 0;
  const writes: RequestInit[] = [];
  vi.stubGlobal("fetch", createDashboardTestFetch(vi.fn(async (_input: RequestInfo | URL, init?: RequestInit) => {
    if (init?.method === "PATCH") {
      writes.push(init);
      return Response.json({ detail: { code: "conflict", message: "Context revision changed", request_id: "metadata-conflict" } }, { status: 409 });
    }
    reads += 1;
    return Response.json(latest);
  })));
  const client = new QueryClient();
  const key = queryKeys.contextDetail("remote", "owner");
  client.setQueryData(key, detail);
  function Surface() {
    const query = useQuery({ queryKey: key, queryFn: () => dashboardContextUiApiV1ContextsContextIdGet("owner", undefined, api.fetch), staleTime: Infinity });
    return query.data ? <EditableMetadata document={query.data} field="title" /> : null;
  }
  const container = document.createElement("div"); document.body.append(container); const root = createRoot(container);
  try {
    await act(async () => root.render(<QueryClientProvider client={client}><Surface /></QueryClientProvider>));
    await act(async () => opener(container).click());
    await change(dialogControl(), "My draft");
    await submit();
    await vi.waitFor(() => expect(client.getQueryData(key)).toEqual(latest), untilObserved);
    expect(reads).toBe(1);
    expect(JSON.parse(String(writes[0]?.body))).toEqual({ expected_revision: 7, title: "My draft" });
    expect(dialogControl().value).toBe("My draft");
    expect(saveButton().disabled).toBe(true);
    await act(async () => cancelButton().click());
    expect(dialogForm()).toBeNull();
    expect(container.querySelector(".personal-inline-metadata p")?.textContent).toBe("Server title");
    await act(async () => opener(container).click());
    expect(dialogControl().value).toBe("Server title");
  } finally {
    await act(async () => root.unmount()); container.remove(); client.clear();
  }
});

it("returns focus to the given element when the dialog closes", async () => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  const client = new QueryClient(); const container = document.createElement("div"); document.body.append(container); const root = createRoot(container);
  try {
    await act(async () => root.render(<QueryClientProvider client={client}><EditableMetadata document={detail} field="title" /></QueryClientProvider>));
    opener(container).focus();
    await act(async () => opener(container).click());
    expect(document.activeElement).not.toBe(opener(container));
    await act(async () => cancelButton().click());
    expect(dialogForm()).toBeNull();
    await vi.waitFor(() => expect(document.activeElement).toBe(opener(container)), untilObserved);
  } finally {
    await act(async () => root.unmount()); container.remove(); client.clear();
  }
});

it("discloses overflowing instructions and edits its complete text", async () => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  const height = vi.spyOn(HTMLElement.prototype, "clientHeight", "get").mockReturnValue(60);
  const scroll = vi.spyOn(HTMLElement.prototype, "scrollHeight", "get").mockReturnValue(240);
  const longInstructions = { ...detail, instructions: "Complete long instructions with recorded evidence. ".repeat(30) };
  const client = new QueryClient(); const container = globalThis.document.createElement("div"); globalThis.document.body.append(container); const root = createRoot(container);
  try {
    await act(async () => root.render(<QueryClientProvider client={client}><EditableMetadata document={longInstructions} field="instructions" /></QueryClientProvider>));
    const disclosure = container.querySelector<HTMLButtonElement>('[aria-expanded="false"]');
    expect(disclosure?.getAttribute("aria-controls")).toBe(container.querySelector(".personal-work-goal-text")?.id);
    await act(async () => disclosure?.click());
    expect(disclosure?.getAttribute("aria-expanded")).toBe("true");
    expect(container.querySelector(".personal-work-goal-text")?.textContent).toBe(longInstructions.instructions);
    await act(async () => opener(container).click());
    expect(dialogControl().value).toBe(longInstructions.instructions);
  } finally {
    await act(async () => root.unmount()); container.remove(); client.clear(); height.mockRestore(); scroll.mockRestore();
  }
});

it("discloses the complete workspace heading and keeps its collapse after the dialog closes", async () => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  const height = vi.spyOn(HTMLElement.prototype, "clientHeight", "get").mockReturnValue(90);
  const scroll = vi.spyOn(HTMLElement.prototype, "scrollHeight", "get").mockReturnValue(450);
  const longTitle = { ...detail, title: "A long workspace title with complete context. ".repeat(30) };
  const client = new QueryClient(); const container = globalThis.document.createElement("div"); globalThis.document.body.append(container); const root = createRoot(container);
  try {
    await act(async () => root.render(<QueryClientProvider client={client}><EditableMetadata document={longTitle} field="title" heading /></QueryClientProvider>));
    const heading = container.querySelector("h1");
    expect(heading?.textContent).toBe(longTitle.title);
    const disclosure = container.querySelector<HTMLButtonElement>('[aria-expanded="false"]');
    expect(disclosure?.textContent).toBe(t("primitives.clampedBlock.showAll"));
    expect(disclosure?.getAttribute("aria-controls")).toBe(heading?.id);
    await act(async () => disclosure?.click());
    expect(disclosure?.getAttribute("aria-expanded")).toBe("true");
    expect(disclosure?.textContent).toBe(t("primitives.clampedBlock.showLess"));
    expect(heading?.textContent).toBe(longTitle.title);
    await act(async () => disclosure?.click());
    expect(disclosure?.getAttribute("aria-expanded")).toBe("false");
    await act(async () => opener(container).click());
    expect(dialogControl().value).toBe(longTitle.title);
    await act(async () => cancelButton().click());
    expect(container.querySelector("h1")?.textContent).toBe(longTitle.title);
    expect(container.querySelector('[aria-expanded="false"]')).not.toBeNull();
  } finally {
    await act(async () => root.unmount()); container.remove(); client.clear(); height.mockRestore(); scroll.mockRestore();
  }
});

it("offers heading expansion only while the collapsed title overflows", async () => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  const height = vi.spyOn(HTMLElement.prototype, "clientHeight", "get").mockReturnValue(90);
  const scroll = vi.spyOn(HTMLElement.prototype, "scrollHeight", "get").mockReturnValue(90);
  let measure: (() => void) | undefined;
  vi.stubGlobal("ResizeObserver", class {
    constructor(callback: ResizeObserverCallback) { measure = () => callback([], this); }
    observe() {}
    unobserve() {}
    disconnect() {}
  });
  const client = new QueryClient(); const container = document.createElement("div"); const root = createRoot(container);
  try {
    await act(async () => root.render(<QueryClientProvider client={client}><EditableMetadata document={detail} field="title" heading /></QueryClientProvider>));
    expect(container.querySelector("h1")?.textContent).toBe(detail.title);
    expect(container.querySelectorAll("button")).toHaveLength(1);
    scroll.mockReturnValue(270);
    await act(async () => measure?.());
    expect(container.querySelector('[aria-expanded="false"]')).not.toBeNull();
    scroll.mockReturnValue(90);
    await act(async () => measure?.());
    expect(container.querySelectorAll("button")).toHaveLength(1);
  } finally {
    await act(async () => root.unmount()); client.clear(); height.mockRestore(); scroll.mockRestore();
  }
});
