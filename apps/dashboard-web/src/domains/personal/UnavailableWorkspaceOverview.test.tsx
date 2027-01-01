// @vitest-environment jsdom
import { createDashboardTestFetch } from "@/__tests__/dashboardTestFetch";
import { untilObserved } from "@/__tests__/observedUpdate";
import { act } from "react";
import { createRoot } from "react-dom/client";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, expect, it, vi } from "vitest";
import { WorkspaceShellStoreProvider } from "@/app/workspaceShellStore";
import { NoticeStoreProvider } from "@/app/noticeStore";
import { Locale, setLocale } from "@/infra/i18n/locale";
import { t } from "@/infra/i18n/t";
import { WorkContextLayoutRoute } from "./WorkContextLayoutRoute";
import { WorkProgressRoute } from "./PersonalProgressRoutes";

vi.mock("@/app/useConnectionApi", async () => {
  const { createApiClient } = await import("@/infra/platform/apiClient");
  return { useConnectionApi: () => ({ connectionId: "remote", api: createApiClient("https://remote.example") }) };
});
vi.mock("@/app/useWorkspaceNavigation", () => ({ useWorkspaceNavigation: () => ({ openPersonalPage: vi.fn(), openContext: vi.fn(), openPlugin: vi.fn() }) }));

const backendSentence = "Context owner is temporarily unavailable.";
const owner = { context_id: "notes", cause: "owner_failed", failure: "records_invalid", plugins: [] };

/** Every read of the workspace answers the same typed 503; the directory states the same owner. */
function unavailableWorkspaceFetch() {
  let reads = 0;
  const fetch = vi.fn<typeof globalThis.fetch>().mockImplementation(async (input) => {
    const path = new URL(String(input), "http://localhost").pathname;
    if (path === "/ui-api/v1/workspaces") {
      return Response.json({ observed_at: 1, items: [{ context_id: "notes", layer: "workspace", parent_context_id: "personal", title: "Notes", instructions: "Keep the notes", lifecycle: null, revision: null, availability: "unavailable", unavailable_reason: "Context current state is unavailable", unavailable_context_id: "notes", unavailable_cause: "owner_failed", unavailable_failure: "records_invalid", unavailable_plugins: [] }] });
    }
    // Each request has its own id, as a Host gives it, fixed when the request
    // arrives: requests a poll sends together must not answer with one id.
    reads += 1;
    const requestId = `read-${reads}`;
    // A Host answers after the read was sent, so its pending state renders.
    await new Promise(resolve => setTimeout(resolve, 20));
    return Response.json({ detail: { code: "unavailable", message: backendSentence, request_id: requestId, detail: owner } }, { status: 503 });
  });
  return { fetch, reads: () => reads };
}

afterEach(() => { setLocale(Locale.EN); vi.restoreAllMocks(); });

it.each([Locale.EN, Locale.ZH_CN])("holds one typed rendering of an unavailable workspace overview across polls in %s", async (locale) => {
  setLocale(locale);
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  const transport = unavailableWorkspaceFetch();
  vi.spyOn(globalThis, "fetch").mockImplementation(createDashboardTestFetch(transport.fetch));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const target = { connectionId: "remote", contextId: "notes", inferenceId: null };
  const container = document.createElement("div"), root = createRoot(container);
  const stated = t("personal.unavailableCause.ownerFailed.records_invalid", { workspace: "Notes" });
  const placeholders = [t("app.router.pendingLabel"), t("personal.loadingWorkPage", { page: t("personal.views.progress") }), t("failure.contextUnavailable"), t("failure.sourceUnavailable"), t("failure.httpStatus", { status: 503 }), backendSentence];
  try {
    await act(async () => root.render(<QueryClientProvider client={client}><WorkspaceShellStoreProvider><NoticeStoreProvider><WorkContextLayoutRoute target={target} page="progress" onNavigate={vi.fn()}><WorkProgressRoute target={target} onNavigate={vi.fn()} /></WorkContextLayoutRoute></NoticeStoreProvider></WorkspaceShellStoreProvider></QueryClientProvider>));
    await vi.waitFor(() => expect(container.querySelector(".availability-notice")?.textContent).toContain(stated), untilObserved);
    // The first reads settle before the steady rendering is taken.
    const settle = () => vi.waitFor(() => expect(client.isFetching() === 0 && client.getQueryCache().findAll().every(query => query.state.status !== "pending")).toBe(true), untilObserved);
    await settle();
    // Nothing reads again until a poll asks: a failed read does not refetch itself.
    const settled = transport.reads();
    await act(async () => { await new Promise(resolve => setTimeout(resolve, 300)); });
    expect(transport.reads()).toBe(settled);
    // Each read carries its own request id; everything else stays as it was.
    const rendering = () => container.innerHTML.replace(/read-\d+/g, "read-*");
    const steady = rendering();
    const shownRequests = () => [...container.querySelectorAll(".failure-note__request-id")].map(node => node.textContent).join(",");
    expect(container.querySelector(".availability-notice-copy")?.textContent).toContain(t("personal.unavailableCause.restart"));
    // The details panel states the same typed facts, not the backend's sentence or status.
    const details = container.querySelector(".availability-notice-details")?.textContent ?? "";
    for (const fact of ["owner_failed", "records_invalid"]) expect(details).toContain(fact);
    expect(container.querySelector(".personal-work-pending-head h2")?.textContent).toBe("Notes");
    for (const placeholder of placeholders) expect(container.textContent).not.toContain(placeholder);
    const observed: string[] = [];
    const recorder = new MutationObserver(() => observed.push(container.textContent ?? ""));
    recorder.observe(container, { subtree: true, childList: true, characterData: true, attributes: true });
    for (let cycle = 0; cycle < 3; cycle += 1) {
      const before = transport.reads(), shownBefore = shownRequests();
      await act(async () => { await client.refetchQueries(); });
      await settle();
      expect(transport.reads()).toBeGreaterThan(before);
      // The poll's own answers are on the page before it is compared, so a
      // rendering that has not caught up cannot pass for a steady one.
      await vi.waitFor(() => expect(shownRequests()).not.toBe(shownBefore), untilObserved);
      expect(rendering()).toBe(steady);
    }
    recorder.disconnect();
    for (const text of observed) {
      expect(text).toContain(stated);
      for (const placeholder of placeholders) expect(text).not.toContain(placeholder);
    }
  } finally {
    await act(async () => root.unmount());
    client.clear();
  }
});
