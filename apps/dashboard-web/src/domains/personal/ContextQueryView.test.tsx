// @vitest-environment jsdom
import { untilObserved } from "@/__tests__/observedUpdate";
import { createDashboardTestFetch } from "@/__tests__/dashboardTestFetch";

import { act, useState } from "react";
import { createRoot } from "react-dom/client";
import { QueryClient, QueryClientProvider, useQuery } from "@tanstack/react-query";
import { expect, it, vi } from "vitest";
import { ContextQueryView } from "./ContextQueryView";
import { t } from "@/infra/i18n/t";

it("preserves the loaded editor and its draft across a failed refresh and recovery", async () => {
  const read = vi.fn<() => Promise<string>>().mockResolvedValue("loaded");
  const previousActEnvironment = globalThis.IS_REACT_ACT_ENVIRONMENT;
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  client.setQueryData(["context"], "loaded");
  const container = document.createElement("div");
  document.body.append(container);
  const root = createRoot(container);
  const retryButton = () => [...container.querySelectorAll<HTMLButtonElement>("button")].find(button => button.textContent === t("personal.retry")) ?? null;
  function Editor({ value }: { value: string }) {
    const [draft, setDraft] = useState(value);
    return <input aria-label="Draft" value={draft} onChange={(event) => setDraft(event.target.value)} />;
  }
  function Surface() {
    const query = useQuery({ queryKey: ["context"], queryFn: read, staleTime: Infinity });
    return <ContextQueryView connectionId="remote" query={query}>{(value) => <Editor value={value} />}</ContextQueryView>;
  }
  try {
    await act(async () => root.render(<QueryClientProvider client={client}><Surface /></QueryClientProvider>));
    const input = container.querySelector("input");
    expect(input).not.toBeNull();
    await act(async () => {
      const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")?.set;
      setter?.call(input, "unsaved draft");
      input?.dispatchEvent(new Event("input", { bubbles: true }));
    });
    read.mockRejectedValueOnce(new Error("The Context changed during the read"));
    await act(async () => { await client.refetchQueries({ queryKey: ["context"] }); });
    await vi.waitFor(() => {
      expect(retryButton()).not.toBeNull();
      expect(container.querySelector("input")).toBe(input);
      expect(input?.value).toBe("unsaved draft");
    }, untilObserved);
    await act(async () => { retryButton()?.click(); });
    await vi.waitFor(() => {
      expect(retryButton()).toBeNull();
      expect(container.querySelector("input")).toBe(input);
      expect(input?.value).toBe("unsaved draft");
    }, untilObserved);
  } finally {
    await act(async () => root.unmount());
    client.clear();
    container.remove();
    globalThis.IS_REACT_ACT_ENVIRONMENT = previousActEnvironment;
  }
});

it.each([["owner", 1], ["other-owner", 2]] as const)("scopes nested owner %s faults while retaining input", async (nestedOwner, alertCount) => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  const { createApiClient } = await import("@/infra/platform/apiClient");
  const api = createApiClient("https://context.example");
  const fetch = vi.fn<typeof globalThis.fetch>().mockImplementation(async input => Response.json({ detail: { code: "unavailable", detail: { context_id: String(input).endsWith("/roots") ? nestedOwner : "owner" }, message: "Context owner is temporarily unavailable.", request_id: "owner-fault" } }, { status: 503, headers: { "X-Request-ID": "owner-fault" } }));
  vi.spyOn(globalThis, "fetch").mockImplementation(createDashboardTestFetch(fetch));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } });
  client.setQueryData(["owner"], "loaded");
  client.setQueryData(["files"], "files loaded");
  function Files() {
    const query = useQuery({ queryKey: ["files"], queryFn: () => api.fetch("/ui-api/v1/contexts/owner/files/roots") });
    return <ContextQueryView connectionId="remote" query={query}>{() => <input aria-label="Retained input" defaultValue="unsaved text" />}</ContextQueryView>;
  }
  function Surface() {
    const query = useQuery({ queryKey: ["owner"], queryFn: () => api.fetch("/ui-api/v1/contexts/owner") });
    return <ContextQueryView connectionId="remote" query={query}>{() => <Files />}</ContextQueryView>;
  }
  const container = document.createElement("div"), root = createRoot(container);
  try {
    await act(async () => root.render(<QueryClientProvider client={client}><Surface /></QueryClientProvider>));
    const input = container.querySelector("input");
    await act(async () => { await client.refetchQueries(); });
    await vi.waitFor(() => expect(container.querySelectorAll('[role="alert"]')).toHaveLength(alertCount), untilObserved);
    expect(container.querySelector("input")).toBe(input);
    expect(input?.value).toBe("unsaved text");
    expect(container.querySelectorAll(".failure-note__request-id")).toHaveLength(alertCount);
    expect([...container.querySelectorAll("button")].filter(button => button.textContent === t("personal.retry"))).toHaveLength(alertCount);
  } finally { await act(async () => root.unmount()); client.clear(); vi.restoreAllMocks(); }
});

it.each([["https://host.example/team-a", 1], ["https://host.example/team-b", 2]] as const)("scopes disconnected nested reads by selected backend %s", async (nestedRoot, alertCount) => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  const { createApiClient } = await import("@/infra/platform/apiClient");
  const ownerApi = createApiClient("https://host.example/team-a");
  const filesApi = createApiClient(nestedRoot);
  const fetch = vi.fn<typeof globalThis.fetch>().mockRejectedValue(new TypeError("Failed to fetch"));
  vi.spyOn(globalThis, "fetch").mockImplementation(createDashboardTestFetch(fetch));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } });
  client.setQueryData(["owner"], "loaded");
  client.setQueryData(["files"], "files loaded");
  function Files() {
    const query = useQuery({ queryKey: ["files"], queryFn: () => filesApi.fetch("/ui-api/v1/contexts/owner/files/roots") });
    return <ContextQueryView connectionId="remote" query={query}>{() => <input aria-label="Retained input" defaultValue="unsaved text" />}</ContextQueryView>;
  }
  function Surface() {
    const query = useQuery({ queryKey: ["owner"], queryFn: () => ownerApi.fetch("/ui-api/v1/contexts/owner") });
    return <ContextQueryView connectionId="remote" query={query}>{() => <Files />}</ContextQueryView>;
  }
  const container = document.createElement("div"), root = createRoot(container);
  try {
    await act(async () => root.render(<QueryClientProvider client={client}><Surface /></QueryClientProvider>));
    const input = container.querySelector("input");
    await act(async () => { await client.refetchQueries(); });
    await vi.waitFor(() => expect(container.querySelectorAll('[role="alert"]')).toHaveLength(alertCount), untilObserved);
    expect(container.querySelector("input")).toBe(input);
    expect(input?.value).toBe("unsaved text");
    expect([...container.querySelectorAll("button")].filter(button => button.textContent === t("personal.retry"))).toHaveLength(alertCount);
  } finally { await act(async () => root.unmount()); client.clear(); vi.restoreAllMocks(); }
});
