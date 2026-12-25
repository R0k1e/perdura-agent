// @vitest-environment jsdom
import { createDashboardTestFetch } from "@/__tests__/dashboardTestFetch";
import { act } from "react";
import { createRoot } from "react-dom/client";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, expect, it, vi } from "vitest";
import {
  ContextObservabilityView,
  type ContextObservabilityViewOutput,
} from "@/generated/ui/schemas";
import { createApiClient } from "@/infra/platform/apiClient";
import { WorkspaceShellStoreProvider } from "@/app/workspaceShellStore";
import { useWorkspaceStore } from "@/app/workspaceStore";
import { ContextLifecycleActions } from "./ContextLifecycleActions";

afterEach(() => vi.unstubAllGlobals());

const figure = (bytes: number) => ({ bytes, sampled_at: "2026-10-23T00:00:00Z", unavailable_reason: null });

function observed(contextId: string): ContextObservabilityViewOutput {
  return ContextObservabilityView.parse({
    context_id: contextId,
    inference_count: 0,
    code_run_count: 0,
    failed_inference_count: 0,
    failed_code_run_count: 0,
    usage: {
      cache_hit_count: 0,
      cache_hit_rate: 0,
      cached_input_tokens: 0,
      cost_basis: "none",
      input_tokens: 0,
      output_tokens: 0,
      total_cost: 0,
      uncached_input_tokens: 0,
    },
    operations: { call_count: 0, failed_count: 0, succeeded_count: 0 },
    warning_count: 0,
    error_count: 0,
    state_bytes: figure(2048),
    subtree_state_bytes: figure(4096),
    subtree_context_count: 3,
  });
}

type Sent = { url: string; method: string };

async function render(contextId: string, lifecycle: "open" | "closed") {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  const sent: Sent[] = [];
  vi.stubGlobal("fetch", createDashboardTestFetch(vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    const method = init?.method ?? "GET";
    if (method === "POST") {
      sent.push({ url, method });
      return url.includes(":delete")
        ? Response.json({ workspace_id: contextId, deleted_context_ids: [contextId], phase: "deleted" })
        : Response.json({ workspace_id: contextId, revision: 4, lifecycle: url.includes(":restore") ? "open" : "closing", cursor: "c" });
    }
    if (url.endsWith("/workspaces") || url.includes("/ui-api/v1/workspaces?")) {
      return Response.json({
        observed_at: 1,
        items: [{
          context_id: contextId,
          layer: "workspace", parent_context_id: "personal",
          availability: "available",
          title: contextId,
          instructions: "",
          lifecycle,
          revision: 3,
        }],
      });
    }
    return Response.json({ workspace_id: contextId, revision: 3, lifecycle, cursor: "c" });
  })));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const container = document.createElement("div");
  document.body.append(container);
  const root = createRoot(container);
  await act(async () =>
    root.render(
      <QueryClientProvider client={client}>
        <WorkspaceShellStoreProvider><ContextLifecycleActions
          api={createApiClient("https://remote.example")}
          connectionId="remote"
          context={observed(contextId)}
          contextId={contextId}
        /></WorkspaceShellStoreProvider>
      </QueryClientProvider>,
    ),
  );
  await settle();
  const cleanup = async () => {
    await act(async () => root.unmount());
    container.remove();
    client.clear();
  };
  return { container, sent, cleanup };
}

async function settle() {
  for (let turn = 0; turn < 5; turn += 1) {
    await act(async () => { await new Promise((resolve) => setTimeout(resolve, 0)); });
  }
}

function button(label: string): HTMLButtonElement | undefined {
  return [...document.querySelectorAll("button")].find((candidate) => candidate.textContent === label);
}

it("archives a workspace after one confirmation", async () => {
  const { sent, cleanup } = await render("work", "open");
  await act(async () => button("Archive")?.click());
  expect(sent).toEqual([]);
  const dialogArchive = [...document.querySelectorAll("button")].filter((candidate) => candidate.textContent === "Archive");
  await act(async () => dialogArchive.at(-1)?.click());
  await settle();
  expect(sent.map((request) => request.url)).toEqual([expect.stringContaining("/workspaces/work:archive")]);
  await cleanup();
});

it("hides lifecycle actions for a nested agent that is not a workspace", async () => {
  const { container, cleanup } = await render("nested", "open");
  // Directory only lists `nested` in this helper when contextId is nested, so this
  // still shows actions. Re-render with a directory that does not contain the target.
  await cleanup();
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  vi.stubGlobal("fetch", createDashboardTestFetch(vi.fn(async (input: RequestInfo | URL) => {
    const url = String(input);
    if (url.endsWith("/workspaces") || url.includes("/ui-api/v1/workspaces?")) {
      return Response.json({ observed_at: 1, items: [] });
    }
    return Response.json({ workspace_id: "nested", revision: 3, lifecycle: "open", cursor: "c" });
  })));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const host = document.createElement("div");
  document.body.append(host);
  const root = createRoot(host);
  await act(async () =>
    root.render(
      <QueryClientProvider client={client}>
        <WorkspaceShellStoreProvider><ContextLifecycleActions
          api={createApiClient("https://remote.example")}
          connectionId="remote"
          context={observed("nested")}
          contextId="nested"
        /></WorkspaceShellStoreProvider>
      </QueryClientProvider>,
    ),
  );
  await settle();
  expect(button("Archive")).toBeUndefined();
  expect(host.querySelector(".observability-lifecycle")).toBeNull();
  await act(async () => root.unmount());
  host.remove();
  client.clear();
  void container;
});

it("offers restore and delete on an archived workspace", async () => {
  const open = await render("work", "open");
  expect(button("Delete")).toBeUndefined();
  await open.cleanup();
  useWorkspaceStore.setState({ activeCenterKind: "settings", selectedContextTarget: { connectionId: "remote", contextId: "work", inferenceId: null } });
  const { sent, cleanup } = await render("work", "closed");
  expect(button("Restore")).toBeDefined();
  await act(async () => button("Delete")?.click());
  expect(document.body.textContent).toContain("(3 in all)");
  expect(document.body.textContent).toContain("4.0 KB");
  const historyEntries = window.history.length;
  await act(async () => button("Delete permanently")?.click());
  await settle();
  expect(sent.map((request) => request.url)).toEqual([expect.stringContaining("/workspaces/work:delete")]);
  expect(window.history.length).toBe(historyEntries);
  expect(useWorkspaceStore.getState().activeCenterKind).toBe("home");
  expect(useWorkspaceStore.getState().selectedContextTarget).toBeNull();
  await cleanup();
});
