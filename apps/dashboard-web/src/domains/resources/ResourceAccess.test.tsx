// @vitest-environment jsdom
import { untilSettled } from "@/__tests__/observedUpdate";
import { createDashboardTestFetch } from "@/__tests__/dashboardTestFetch";
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, describe, expect, it, vi } from "vitest";
import { createApiClient } from "@/infra/platform/apiClient";
import { ContextResourceGrantsPatchRequest, type ContextResourceGrantOutput, type DashboardContextResourceGrantsViewOutput } from "@/generated/ui/schemas";
import { t } from "@/infra/i18n/t";
import { queryKeys } from "@/infra/query/keys";
import { ResourceAccess, type ResourceAccessSelection } from "./ResourceAccess";

vi.mock("@/app/useConnectionApi", () => ({ useConnectionApi: () => ({ api: createApiClient("https://remote.example") }) }));

let root: Root | undefined;
let client: QueryClient | undefined;
afterEach(async () => {
  await act(async () => root?.unmount());
  client?.clear();
  document.body.replaceChildren();
  vi.unstubAllGlobals();
});

const memory: ContextResourceGrantOutput = { resource: "memory", audience: "context", grantee_context_id: "reader", export_id: null, access: "read_only", extent: "node" };
const exported: ContextResourceGrantOutput = { resource: "export", audience: "all_contexts", grantee_context_id: null, export_id: "report-v1", access: "read_only", extent: "node" };

async function settle() {
  if (client !== undefined) await untilSettled(client);
}

async function render(grants: ContextResourceGrantOutput[] = [], failures = 0, inferenceId: string | null = null, readOnly = false, resource: ResourceAccessSelection = { kind: "memory" }, directoryFailure = false) {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  Element.prototype.scrollIntoView = vi.fn();
  let current: DashboardContextResourceGrantsViewOutput = { context_id: "source", revision: 17, read_only: readOnly, resource_grants: grants };
  const patches: Array<{ url: string; body: unknown; key: string | null }> = [];
  const fetch = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    if (String(input).endsWith("/workspaces") && directoryFailure) return Response.json({ detail: "Directory unavailable" }, { status: 503 });
    if (String(input).endsWith("/workspaces")) return Response.json({ observed_at: 1, items: ["reader", "source"].map((context_id) => ({ context_id, title: context_id === "reader" ? "Reader work" : "Source work", availability: "available", instructions: "", lifecycle: "open", layer: "workspace", parent_context_id: null, revision: 1 })) });
    if (init?.method === "PATCH") {
      const rawBody: unknown = JSON.parse(String(init.body));
      const body = ContextResourceGrantsPatchRequest.parse(rawBody);
      patches.push({ url: String(input), body: rawBody, key: new Headers(init.headers).get("Idempotency-Key") });
      if (failures-- > 0) throw new TypeError("Connection interrupted");
      current = { ...current, revision: current.revision + 1, resource_grants: body.resource_grants };
    }
    return Response.json(current);
  });
  vi.stubGlobal("fetch", createDashboardTestFetch(fetch));
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } });
  client = queryClient;
  const container = document.createElement("div");
  document.body.append(container);
  root = createRoot(container);
  await act(async () => root?.render(<QueryClientProvider client={queryClient}><ResourceAccess target={{ connectionId: "remote", contextId: "source", inferenceId }} resource={resource} /></QueryClientProvider>));
  await settle();
  const setReadOnly = async () => {
    current = { ...current, read_only: true };
    await act(async () => { queryClient.setQueryData([...queryKeys.contextScope("remote", "source"), "resource-grants"], current); });
    await settle();
  };
  return { container, patches, fetch, setReadOnly };
}

async function choose(container: HTMLElement, label: string, option: string) {
  const field = [...container.querySelectorAll("label")].find((entry) => entry.textContent?.includes(label));
  const trigger = field?.querySelector("button");
  expect(trigger).toBeDefined();
  await act(async () => trigger?.click());
  const selected = [...document.querySelectorAll<HTMLElement>('[role="option"]')].find((entry) => entry.textContent === option);
  expect(selected).toBeDefined();
  await act(async () => selected?.click());
}

async function share(container: HTMLElement) {
  await act(async () => container.querySelector("form")?.dispatchEvent(new Event("submit", { bubbles: true, cancelable: true })));
  await settle();
}

describe("source Context resource grants", () => {
  it("keeps read-only grants visible with every authoring control disabled", async () => {
    const { container, patches } = await render([memory, exported], 0, null, true);
    expect(container.querySelector("h2, h3")?.textContent).toBe(t("personal.sharing.resources.memory.title"));
    expect(container.querySelectorAll(".context-resource-grant-row")).toHaveLength(1);
    expect(container.textContent).toContain("Reader work");
    expect([...container.querySelectorAll(".context-resource-grant-row > div > span")].map((item) => item.textContent)).toEqual(["Reader work", t("personal.sharing.read_only")]);
    const controls = [...container.querySelectorAll<HTMLButtonElement | HTMLInputElement>("button, input")];
    expect(controls.length).toBeGreaterThan(0);
    for (const control of controls) expect(control.disabled).toBe(true);
    expect(patches).toHaveLength(0);
  });

  it("refuses a prepared draft and revocation after its source becomes read only", async () => {
    const { container, patches, setReadOnly } = await render([memory]);
    await choose(container, t("personal.sharing.grantee"), "Reader work");
    await setReadOnly();
    expect(container.textContent).toContain("Reader work");
    await share(container);
    await act(async () => container.querySelector<HTMLButtonElement>(".context-resource-grant-row button")?.click());
    await settle();
    expect(container.querySelectorAll(".context-resource-grant-row")).toHaveLength(1);
    expect(patches).toHaveLength(0);
  });

  it("revokes only the selected grant, preserving every native service field and observed revision", async () => {
    const { container, patches } = await render([memory, exported]);
    await act(async () => container.querySelector<HTMLButtonElement>(".context-resource-grant-row button")?.click());
    await settle();
    expect(patches).toHaveLength(1);
    expect(patches[0]?.url).toBe("https://remote.example/ui-api/v1/contexts/source/resource-grants");
    expect(patches[0]?.body).toEqual({ expected_revision: 17, resource_grants: [exported] });
    expect(patches[0]?.key).toBeTruthy();
  });

  it("authors separate node and subtree Context control grants without widening the recipient", async () => {
    const { container, patches } = await render([], 0, null, false, { kind: "context" });
    expect(container.querySelector("h2, h3")?.textContent).toBe(t("personal.sharing.resources.context.title"));
    await choose(container, t("personal.sharing.grantee"), "Reader work");
    await share(container);
    const node = { resource: "context", audience: "context", grantee_context_id: "reader", export_id: null, access: "read_only", extent: "node" };
    expect(patches[0]?.body).toEqual({ expected_revision: 17, resource_grants: [node] });
    expect([...container.querySelectorAll(".context-resource-grant-row > div > span")].map((item) => item.textContent)).toEqual(["Reader work", t("personal.sharing.read_only"), t("personal.sharing.node")]);
    await choose(container, t("personal.sharing.extent"), t("personal.sharing.subtree"));
    await share(container);
    expect(patches[1]?.body).toEqual({ expected_revision: 18, resource_grants: [node, { ...node, extent: "subtree" }] });
    await share(container);
    expect(patches).toHaveLength(2);
  });

  it("authors a selected real export read-only while preserving memory grants", async () => {
    const resource: ResourceAccessSelection = { kind: "export", export: { context_id: "source", export_id: "report-v1", resource_id: "report-file", version: "version-1", content_digest: "a".repeat(64), label: "Quarterly report" } };
    const { container, patches } = await render([memory], 0, null, false, resource);
    expect(container.querySelector("h2, h3")?.textContent).toBe(t("personal.sharing.resources.export.title"));
    await choose(container, t("personal.sharing.audience"), t("personal.sharing.allContexts"));
    await share(container);
    expect(patches[0]?.body).toEqual({ expected_revision: 17, resource_grants: [memory, exported] });
    expect([...container.querySelectorAll(".context-resource-grant-row > div > span")].map((item) => item.textContent)).toEqual([t("personal.sharing.allContexts"), t("personal.sharing.read_only")]);
  });

  it("authors memory access for a selected work without changing Context access", async () => {
    const contextGrant: ContextResourceGrantOutput = { ...memory, resource: "context", extent: "subtree" };
    const { container, patches } = await render([contextGrant]);
    await choose(container, t("personal.sharing.grantee"), "Reader work");
    await choose(container, t("personal.sharing.access"), t("personal.sharing.read_write"));
    await share(container);
    expect(patches[0]?.body).toEqual({ expected_revision: 17, resource_grants: [contextGrant, { ...memory, access: "read_write" }] });
  });

  it("reuses one mutation identity after a transport failure and gives changed payloads a new identity", async () => {
    const { container, patches } = await render([memory, exported], 1);
    const revoke = () => container.querySelector<HTMLButtonElement>(".context-resource-grant-row button")?.click();
    await act(async () => revoke());
    await settle();
    await act(async () => revoke());
    await settle();
    expect(patches).toHaveLength(2);
    expect(patches[1]).toEqual(patches[0]);
    await choose(container, t("personal.sharing.grantee"), "Reader work");
    await share(container);
    expect(patches).toHaveLength(3);
    expect(patches[2]?.key).not.toBe(patches[1]?.key);
    expect(patches[2]?.body).toEqual({ expected_revision: 18, resource_grants: [exported, memory] });
  });

  it("does not read or write live grants for a frozen Run", async () => {
    const { container, fetch } = await render([memory], 0, "frozen");
    expect(container.textContent).toBe("");
    expect(fetch).toHaveBeenCalledTimes(0);
  });
  it("shows a failed recipient read while keeping exact revocation available", async () => {
    const { container, patches } = await render([memory, exported], 0, null, false, { kind: "memory" }, true);
    expect(container.querySelector(".failure-note, [role=alert]")).toBeTruthy();
    expect(container.querySelectorAll("form")).toHaveLength(0);
    const successfulEmptyDirectoryMessage = t("personal.sharing.noRecipients");
    expect(container.textContent).not.toContain(successfulEmptyDirectoryMessage);
    expect(container.querySelector(".context-resource-grant-row details code")?.textContent).toBe("reader");
    await share(container);
    expect(patches).toHaveLength(0);
    await act(async () => container.querySelector<HTMLButtonElement>(".context-resource-grant-row button")?.click());
    await settle();
    expect(patches[0]?.body).toEqual({ expected_revision: 17, resource_grants: [exported] });
  });

  it("refuses an export belonging to another source before any read or write", async () => {
    const resource: ResourceAccessSelection = { kind: "export", export: { context_id: "other-source", export_id: "report-v1", resource_id: "file", version: "version-1", content_digest: "a".repeat(64), label: "Other report" } };
    const { container, fetch } = await render([], 0, null, false, resource);
    expect(container.textContent).toBe("");
    expect(fetch).toHaveBeenCalledTimes(0);
  });

});
