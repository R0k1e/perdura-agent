// @vitest-environment jsdom
import { untilObserved, untilSettled } from "@/__tests__/observedUpdate";
import { createDashboardTestFetch } from "@/__tests__/dashboardTestFetch";
import { act } from "react";
import { createRoot } from "react-dom/client";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { describe, expect, it, vi } from "vitest";
import { WorkSubmissionDialog } from "./WorkCollectionRoutes";
import { getLocale, Locale, setLocale } from "@/infra/i18n/locale";

vi.mock("@/app/useConnectionApi", async () => {
  const { createApiClient } = await import("@/infra/platform/apiClient");
  return { useConnectionApi: () => ({ connectionId: "remote", api: createApiClient("https://remote.example") }) };
});

describe("committed submission review", () => {
  it("opens recorded work associations at their receiving Context without borrowing source ownership", async () => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    const submission = { context_id: "receiving-owner", result_id: "submission", source_context_id: "source-owner", source_inference_id: "source-run", title: "Reviewed report", resources: [{ resource_id: "immutable-report", name: "report.pdf", media_type: "application/pdf" }], primary_resource_id: null, work_item_id: "review-item", version: 1, committed_at: 1 };
    const titles = new Map([["review-item", "Review the evidence"]]);
    const progress = { context_id: "receiving-owner", cursor: "progress-cursor", observed_at: 1, pending_requests: [], inferences: [], plan_counts: null, attention_inference_id: null, continuation_conditions: [], work_items: [...titles].map(([work_item_id, goal]) => ({ context_id: "receiving-owner", work_item_id, goal, phase: "active", done_when: null, result_ids: [], refs: [], wait: null, codeRuns: [] })) };
    URL.createObjectURL = vi.fn(() => "blob:report");
    URL.revokeObjectURL = vi.fn();
    const fetch = vi.fn<typeof globalThis.fetch>().mockImplementation(async (input) => String(input).includes("/resources/") ? new Response("PDF", { headers: { "Content-Type": "application/pdf" } }) : Response.json(String(input).endsWith("/progress") ? progress : { context_id: "receiving-owner", cursor: "cursor", observed_at: 1, submission, versions: [] }));
    vi.spyOn(globalThis, "fetch").mockImplementation(createDashboardTestFetch(fetch));
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const container = document.createElement("div");
    document.body.append(container);
    const root = createRoot(container);
    const navigate = vi.fn();
    const target = { connectionId: "remote", contextId: "receiving-owner", inferenceId: null };
    try {
      await act(async () => root.render(<QueryClientProvider client={client}><WorkSubmissionDialog target={target} submissionId="submission" onNavigate={navigate} onClose={vi.fn()} /></QueryClientProvider>));
      await untilSettled(client);
      expect(fetch.mock.calls[0]?.[0]).toBe("https://remote.example/ui-api/v1/contexts/receiving-owner/results/submission");
      await act(async () => { await vi.waitFor(() => expect(document.body.textContent).toContain("Review the evidence"), untilObserved); });
      for (const workItemId of [submission.work_item_id]) {
        const association = Array.from(document.querySelectorAll("button")).find((button) => button.textContent === titles.get(workItemId));
        expect(association).toBeDefined();
        await act(async () => association?.click());
        expect(navigate).toHaveBeenLastCalledWith(target, "progress", { kind: "work_item", workItemId });
      }
      const resource = Array.from(document.querySelectorAll("button")).find((button) => button.textContent === "report.pdf");
      expect(resource?.classList.contains("btn--link")).toBe(true);
      await act(async () => resource?.click());
      expect(fetch.mock.calls.at(-1)?.[0]).toBe("https://remote.example/ui-api/v1/contexts/receiving-owner/resources/immutable-report");
      expect(fetch.mock.calls.map((call) => String(call[0])).filter((path) => path.endsWith("/progress"))).toEqual(["https://remote.example/ui-api/v1/contexts/receiving-owner/progress"]);
    } finally {
      await act(async () => root.unmount());
      container.remove();
      client.clear();
      vi.restoreAllMocks();
    }
  });

  it.each([[Locale.EN, "Perdura"], [Locale.ZH_CN, "Perdura"]] as const)("names result sources by workspace and calls the personal source Perdura in %s", async (locale, personalAgent) => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    const previousLocale = getLocale();
    setLocale(locale);
    const runtimeDefaultEndpointName = "Assistant";
    const workspaceName = "Price watch";
    const instructions = "Watch daily prices for all the listed suppliers and record each change. ".repeat(15);
    const submission = (source: string) => ({ context_id: source, result_id: `from-${source}`, source_context_id: source, source_inference_id: "run", title: "Weekly report", resources: [{ resource_id: "report", name: "report.pdf", media_type: "application/pdf" }], primary_resource_id: null, work_item_id: "item", version: 1, committed_at: 1 });
    const fetch = vi.fn<typeof globalThis.fetch>().mockImplementation(async (input) => {
      const path = new URL(String(input)).pathname;
      if (path.endsWith("/personal-context")) return Response.json({ context_id: "personal", responsible: null });
      if (path.endsWith("/workspaces")) return Response.json({ observed_at: 1, items: [{ context_id: "workspace", title: workspaceName, title_is_fallback: false, instructions, layer: "workspace", parent_context_id: "personal", lifecycle: "open", revision: 1, availability: "available" }] });
      const source = path.split("/contexts/")[1]?.split("/")[0] ?? "";
      if (path.endsWith("/progress")) return Response.json({ context_id: source, cursor: "1", observed_at: 1, pending_requests: [], inferences: [], plan_counts: null, attention_inference_id: null, continuation_conditions: [], work_items: [] });
      if (path.includes("/results/")) return Response.json({ context_id: source, cursor: "1", observed_at: 1, submission: submission(source), versions: [] });
      return Response.json({ context_id: source, layer: "workspace", parent_context_id: null, title: "Watch prices", instructions: "Watch prices", lifecycle: "open", revision: 1, cursor: "1", observed_at: 1, application_count: 0, responsible: { endpoint_id: `context:${source}`, display_name: runtimeDefaultEndpointName, role: "Workspace agent", driver: { model_id: null, description: "" } } });
    });
    vi.spyOn(globalThis, "fetch").mockImplementation(createDashboardTestFetch(fetch));
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const container = document.createElement("div");
    document.body.append(container);
    const root = createRoot(container);
    const dialog = (source: string) => <QueryClientProvider client={client}><WorkSubmissionDialog target={{ connectionId: "remote", contextId: source, inferenceId: null }} submissionId={`from-${source}`} onNavigate={vi.fn()} onClose={vi.fn()} /></QueryClientProvider>;
    const head = () => document.querySelector(".result-dialog")?.textContent ?? "";
    try {
      await act(async () => root.render(dialog("workspace")));
      await act(async () => { await vi.waitFor(() => expect(head()).toContain(workspaceName), untilObserved); });
      expect(head()).not.toContain(runtimeDefaultEndpointName);
      expect(head()).not.toContain(instructions);
      await act(async () => root.render(dialog("personal")));
      await act(async () => { await vi.waitFor(() => expect(head()).toContain(personalAgent), untilObserved); });
      expect(head()).not.toContain(runtimeDefaultEndpointName);
    } finally {
      setLocale(previousLocale);
      await act(async () => root.unmount());
      container.remove();
      client.clear();
      vi.restoreAllMocks();
    }
  });
});
