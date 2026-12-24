// @vitest-environment jsdom
import { untilObserved } from "@/__tests__/observedUpdate";
import { createDashboardTestFetch } from "@/__tests__/dashboardTestFetch";
import { act } from "react";
import { createRoot } from "react-dom/client";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, expect, it, vi } from "vitest";
import { t } from "@/infra/i18n/t";
import { getLocale, Locale, setLocale } from "@/infra/i18n/locale";
import { createApiClient } from "@/infra/platform/apiClient";
import { ConversationRunFailure } from "./runFailure";

afterEach(() => { vi.restoreAllMocks(); });

const target = { connectionId: "remote", contextId: "personal", inferenceId: null };

async function render(run: { inference_id: string; failure: string | null; failure_cause: "environment_failed" | "agent_reported" | "limit_reached" | null; failure_limit?: "no_progress" | "compute_ceiling" | null }) {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  const writes: { path: string; body: unknown }[] = [];
  vi.spyOn(globalThis, "fetch").mockImplementation(createDashboardTestFetch(vi.fn<typeof globalThis.fetch>().mockImplementation(async (input, init) => {
    const path = new URL(String(input)).pathname;
    if (init?.method === "POST") { writes.push({ path, body: JSON.parse(String(init.body)) }); return Response.json({ context_id: "personal", control_revision: 4, status: "working", goal_status: "pending" }); }
    if (path.endsWith("/state")) return Response.json({ context_id: "personal", control_revision: 3, status: "failed", goal_status: "pending" });
    if (path.endsWith("/codeRuns")) return Response.json({ context_id: "personal", inference_id: run.inference_id, observed_at: 1, items: [], next_cursor: null });
    return Response.json({});
  })));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } });
  const container = document.createElement("div"), root = createRoot(container), navigate = vi.fn();
  await act(async () => root.render(<QueryClientProvider client={client}><ConversationRunFailure api={createApiClient("https://owner.example")} target={target} inferenceId={run.inference_id} run={run} retryable onNavigate={navigate} /></QueryClientProvider>));
  const button = (label: string) => [...container.querySelectorAll("button")].find(item => item.textContent === label);
  const shown = (condition: () => void) => act(async () => { await vi.waitFor(condition, untilObserved); });
  await shown(() => expect(container.querySelector(".run-failure-cause")).not.toBeNull());
  return { container, navigate, writes, button, shown, done: async () => { await act(async () => root.unmount()); client.clear(); } };
}

it("states the cause above the conversation, opens the failed run's records and tries again through the retry control", async () => {
  const diagnostic = "ValueError: invalid input";
  const view = await render({ inference_id: "failed", failure: diagnostic, failure_cause: "environment_failed" });
  expect(view.container.querySelector(".failure-note__details")?.textContent).toContain(diagnostic);
  await act(async () => view.button(t("personal.runFailure.details"))?.click());
  expect(view.navigate).toHaveBeenCalledWith({ ...target, inferenceId: "failed" }, "records", { kind: "inference" });
  // The retry control is offered once the Context's revision has been read.
  await view.shown(() => expect(view.button(t("personal.overview.tryAgain"))?.hasAttribute("disabled")).toBe(false));
  await act(async () => view.button(t("personal.overview.tryAgain"))?.click());
  await view.shown(() => expect(view.writes).toEqual([{ path: "/ui-api/v1/contexts/personal:retry", body: { expected_revision: 3 } }]));
  await view.done();
});

it("states a failure with no recorded cause as an error, still with its details", async () => {
  const view = await render({ inference_id: "failed", failure: null, failure_cause: null });
  expect(view.container.querySelector(".run-failure-cause")?.textContent).toBeTruthy();
  expect(view.container.querySelector(".failure-note__details")).toBeNull();
  expect(view.button(t("personal.runFailure.details"))).toBeDefined();
  await view.done();
});

it.each([Locale.EN, Locale.ZH_CN])("states a limit-stopped run by its typed cause in %s, with the runtime's sentence only in technical details", async locale => {
  const previous = getLocale();
  setLocale(locale);
  const recorded = "No progress in CodeRuns 2..6: no new input, no state change and no new observation";
  try {
    const view = await render({ inference_id: "failed", failure: recorded, failure_cause: "limit_reached" });
    expect(view.container.querySelector(".run-failure-cause")?.textContent).toBe(t("personal.runFailure.cause.limit_reached"));
    const details = view.container.querySelector(".failure-note__details");
    expect(details?.textContent).toContain(recorded);
    const visible = [...view.container.querySelectorAll(".run-failure-card > *")].filter(node => node !== details && !node.contains(details)).map(node => node.textContent).join(" ");
    expect(visible).not.toContain(recorded);
    await view.done();
  } finally { setLocale(previous); }
});

it.each([Locale.EN, Locale.ZH_CN])("names the limit a no-progress and a compute-ceiling run reached in %s", async locale => {
  const previous = getLocale();
  setLocale(locale);
  try {
    const named: string[] = [];
    for (const limit of ["no_progress", "compute_ceiling"] as const) {
      const view = await render({ inference_id: `failed-${limit}`, failure: "recorded", failure_cause: "limit_reached", failure_limit: limit });
      const cause = view.container.querySelector(".run-failure-cause")?.textContent ?? "";
      expect(cause).toBe(t(`personal.runFailure.limit.${limit}`));
      named.push(cause);
      await view.done();
    }
    // Each limit is named for itself, not as the generic limit sentence.
    expect(new Set([...named, t("personal.runFailure.cause.limit_reached")]).size).toBe(3);
  } finally { setLocale(previous); }
});
