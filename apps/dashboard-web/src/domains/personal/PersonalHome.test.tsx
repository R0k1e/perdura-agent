// @vitest-environment jsdom
import { untilObserved } from "@/__tests__/observedUpdate";
import { createDashboardTestFetch } from "@/__tests__/dashboardTestFetch";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import type { DashboardContextDirectoryItemViewOutput } from "@/generated/ui/schemas";
import { queryKeys } from "@/infra/query/keys";
import { PersonalHomeRoute } from "./PersonalProgressRoutes";
import { FirstUseExamples } from "./PersonalHome";
import { getLocale, Locale, setLocale } from "@/infra/i18n/locale";
import { act } from "react";
import { createRoot } from "react-dom/client";
import { expect, it, vi } from "vitest";
import { WorkspaceShellStoreProvider } from "@/app/workspaceShellStore";
import { t } from "@/infra/i18n/t";

vi.mock("@/app/useConnectionApi", async () => { const { createApiClient } = await import("@/infra/platform/apiClient"); return { useConnectionApi: () => ({ connectionId: "local", api: createApiClient("https://home.example") }) }; });

it.each([false, true])("converges local multi-query read failures into one notice with retained data=%s", async (retained) => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } });
  const submission = { context_id: "healthy", source_context_id: null, source_run_id: null, result_id: "report", title: "Healthy report", primary_resource_id: null, resources: [{ resource_id: "report-resource", name: "report.md" }], work_item_id: "work", version: 1, committed_at: 1 };
  if (retained) {
    client.setQueryData(queryKeys.homeDirectory("local"), { observed_at: 1, items: [{ context_id: "healthy", layer: "workspace", parent_context_id: "personal", availability: "available", title: "Healthy workspace", goal: "Read evidence", lifecycle: "open", revision: 1 }] });
    client.setQueryData(queryKeys.contextAttention("local"), { observed_at: 1, sources: [], pending_requests: [], alerts: [], failed_runs: [], submissions: [{ ...submission, title: "Latest attention report", unseen: true }] });

  }
  const fetch = vi.fn<typeof globalThis.fetch>().mockImplementation(async input => {
    const path = new URL(String(input)).pathname;
    return Response.json({ detail: { code: "unavailable", message: "Store is unavailable", detail: { context_id: "fault-source" }, request_id: path } }, { status: 503 });
  });
    vi.spyOn(globalThis, "fetch").mockImplementation(createDashboardTestFetch(fetch));
  const container = document.createElement("div"), root = createRoot(container);
  try {
    await act(async () => root.render(<QueryClientProvider client={client}><WorkspaceShellStoreProvider><PersonalHomeRoute onNavigate={vi.fn()} /></WorkspaceShellStoreProvider></QueryClientProvider>));
    await act(async () => { await client.refetchQueries(); });
    await act(async () => { await vi.waitFor(() => expect(container.querySelectorAll(".availability-notice")).toHaveLength(1), untilObserved); });
    expect(container.querySelectorAll('[role="alert"], [role="status"]')).toHaveLength(1);
    expect(container.querySelectorAll(".availability-notice details")).toHaveLength(1);
    expect(new Set([...container.querySelectorAll(".failure-note__request-id")].map(node => node.textContent)).size).toBeGreaterThanOrEqual(2);
    if (retained) {
      expect(container.querySelector("[data-home-block=idle] strong")?.textContent).toContain("Healthy workspace");
      expect(container.querySelector(".home-deliveries")).not.toBeNull();
    }
  } finally { await act(async () => root.unmount()); client.clear(); vi.restoreAllMocks(); }
});

it("lists a workspace waiting on a timer in the block its filter counts, with the waiting dot, and keeps its trigger under Next", async () => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } });
  const unnamed = "abcdef0123456789".repeat(4);
  const workspace = (title: string, extra: Partial<DashboardContextDirectoryItemViewOutput> = {}): DashboardContextDirectoryItemViewOutput => ({
    context_id: title, title: `${title} desk`, goal: `Handle ${title} work`, revision: 1, lifecycle: "open", layer: "workspace", availability: "available", parent_context_id: "personal", waits_only_for_reply: false, ...extra,
  });
  const run = { context_id: "Timer", run_id: unnamed, name: unnamed, admitted_at: 20, phase: "waiting" as const };
  const items = [
    workspace("Quiet"),
    workspace("Delivery"),
    workspace("Timer", { latest_run: run, next_timer_fire_at: 300 }),
    workspace("Active", { latest_run: { ...run, phase: "running" } }),
    workspace("Failed", { latest_run: { ...run, phase: "failed" }, failed_run_count: 1 }),
    workspace("Approval", { pending_request_count: 1 }),
  ];
  const totals = { active_seconds: 10, step_count: 1, input_tokens: 0, output_tokens: 0, cost: 0, cost_basis: "billed", received_count: 0, answered_count: 0 };
  client.setQueryData(queryKeys.homeDirectory("local"), { observed_at: 20, items, home: [{
    context_id: "Timer", updated_at: 20, totals, working: false, work: null,
    triggers: [{ event_id: "timer", source_message_id: "registered", next_fire_at: 300, source: { kind: "timer", schedule: "every", seconds: 60, max_fires: 9 } }],
  }] });
  client.setQueryData(queryKeys.contextAttention("local"), { observed_at: 20, sources: items, pending_requests: [], alerts: [], failed_runs: [], submissions: [{
    context_id: "Delivery", result_id: "file-version", title: "Recent report", committed_at: 20, version: 1, unseen: true,
    resources: [{ resource_id: "file", name: "report.md" }],
  }] });
  const container = document.createElement("div"), root = createRoot(container);
  const open = vi.fn();
  try {
    await act(async () => root.render(<QueryClientProvider client={client}><WorkspaceShellStoreProvider><PersonalHomeRoute onNavigate={open} /></WorkspaceShellStoreProvider></QueryClientProvider>));
    const next = container.querySelector<HTMLButtonElement>("[data-home-block=next] li button");
    expect(next?.querySelector("strong")?.textContent).toBe("Timer desk");
    expect(next?.querySelector("time")?.dateTime).toBe(new Date(300_000).toISOString());
    expect(container.querySelector("[data-home-block=idle]")?.textContent).not.toContain("Timer desk");
    const inProgress = container.querySelector("[data-home-block=working]");
    const listed = [...(inProgress?.querySelectorAll("li") ?? [])];
    const timer = listed.find(row => row.querySelector("strong")?.textContent === "Timer desk");
    expect(timer?.querySelector(".status-dot")?.classList.contains("is-wait")).toBe(true);
    expect(inProgress?.querySelector("h2, h3")?.textContent).toBe(t("personal.homeNow.blocks.working"));
    const chip = [...container.querySelectorAll<HTMLButtonElement>("button[aria-pressed]")].find(button => button.textContent?.startsWith(t("personal.receiptDirectory.states.inProgress")));
    expect(chip?.textContent).toBe(`${t("personal.receiptDirectory.states.inProgress")} ${listed.length}`);
    await act(async () => chip?.click());
    const results = [...container.querySelectorAll(".receipt-directory-entry")];
    expect(results.map(row => row.querySelector(".receipt-directory-title strong")?.textContent).sort()).toEqual(listed.map(row => row.querySelector("strong")?.textContent).sort());
    expect(results.find(row => row.textContent?.includes("Timer desk"))?.querySelector(".status-dot")?.className).toBe(timer?.querySelector(".status-dot")?.className);
    await act(async () => [...container.querySelectorAll<HTMLButtonElement>("button[aria-pressed]")].find(button => button.textContent?.startsWith(t("personal.receiptDirectory.states.all")))?.click());
    expect(container.textContent).not.toContain(unnamed);
    await act(async () => container.querySelector<HTMLButtonElement>("[data-home-block=next] li button")?.click());
    expect(open).toHaveBeenCalledWith({ connectionId: "local", contextId: "Timer", runId: null }, "triggers");
  } finally { await act(async () => root.unmount()); client.clear(); }
});

it.each([[Locale.EN, "Telegram", "飞书"], [Locale.ZH_CN, "飞书", "Telegram"]] as const)("offers the messaging starter for the app a %s reader uses", async (locale, named, other) => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  const previousLocale = getLocale();
  setLocale(locale);
  const container = document.createElement("div"), root = createRoot(container);
  try {
    await act(async () => root.render(<WorkspaceShellStoreProvider><FirstUseExamples target={{ connectionId: "local", contextId: "personal", runId: null }} /></WorkspaceShellStoreProvider>));
    const prompts = [...container.querySelectorAll(".chat-starter-prompt")].map(node => node.textContent ?? "");
    expect(prompts.filter(prompt => prompt.includes(named))).toHaveLength(1);
    expect(prompts.filter(prompt => prompt.includes(other))).toHaveLength(0);
  } finally { await act(async () => root.unmount()); setLocale(previousLocale); }
});

it("lists a workspace whose work failed as waiting for the person, counted as attention counts it, with its held timer not scheduled", async () => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } });
  const failedRun = { context_id: "Recurring", run_id: "failed", name: "Tick", admitted_at: 30, phase: "failed" as const, failure_cause: "model_request_failed" as const };
  const workspace = (title: string, extra: Partial<DashboardContextDirectoryItemViewOutput> = {}): DashboardContextDirectoryItemViewOutput => ({
    context_id: title, title: `${title} desk`, goal: `Handle ${title} work`, revision: 1, lifecycle: "open", layer: "workspace", availability: "available", parent_context_id: "personal", waits_only_for_reply: false, ...extra,
  });
  const items = [
    workspace("Quiet"),
    workspace("Recurring", { latest_run: failedRun, failed_run_count: 1, next_timer_fire_at: 300, firings_held_until: "retry" }),
  ];
  const totals = { active_seconds: 10, step_count: 1, input_tokens: 0, output_tokens: 0, cost: 0, cost_basis: "billed", received_count: 0, answered_count: 0 };
  client.setQueryData(queryKeys.homeDirectory("local"), { observed_at: 40, items, home: [{
    context_id: "Recurring", updated_at: 30, totals, working: false, work: null,
    triggers: [{ event_id: "tick", source_message_id: "registered", next_fire_at: 300, source: { kind: "timer", schedule: "every", seconds: 45, max_fires: null } }],
  }] });
  client.setQueryData(queryKeys.contextAttention("local"), { observed_at: 40, sources: items, pending_requests: [], alerts: [], failed_runs: [failedRun], submissions: [] });
  const container = document.createElement("div"), root = createRoot(container);
  const open = vi.fn();
  try {
    await act(async () => root.render(<QueryClientProvider client={client}><WorkspaceShellStoreProvider><PersonalHomeRoute onNavigate={open} /></WorkspaceShellStoreProvider></QueryClientProvider>));
    await vi.waitFor(() => expect(container.querySelector("[data-home-block=waiting]")?.textContent).toContain("Recurring desk"), untilObserved);
    const waiting = container.querySelector("[data-home-block=waiting]");
    expect(waiting?.querySelector(".status-dot")?.classList.contains("is-danger")).toBe(true);
    expect(waiting?.textContent).toContain(t("personal.agentLine.firingsHeldRetry"));
    expect(container.querySelector("[data-home-block=idle]")?.textContent).not.toContain("Recurring desk");
    expect(container.querySelector("[data-home-block=next]")).toBeNull();
    const chip = [...container.querySelectorAll<HTMLButtonElement>("button")].find(button => button.textContent?.startsWith(t("personal.receiptDirectory.states.waitingOnYou")));
    expect(chip?.textContent).toBe(`${t("personal.receiptDirectory.states.waitingOnYou")} 1`);
    await act(async () => waiting?.querySelector<HTMLButtonElement>("li button")?.click());
    expect(open).toHaveBeenCalledWith({ connectionId: "local", contextId: "Recurring", runId: null }, "progress");
  } finally { await act(async () => root.unmount()); client.clear(); }
});

it.each([Locale.EN, Locale.ZH_CN])("lists a paused workspace as paused in %s, not idle", async locale => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  const previousLocale = getLocale();
  setLocale(locale);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } });
  const workspace = (title: string, extra: Partial<DashboardContextDirectoryItemViewOutput> = {}): DashboardContextDirectoryItemViewOutput => ({
    context_id: title, title: `${title} desk`, goal: `Handle ${title} work`, revision: 1, lifecycle: "open", layer: "workspace", availability: "available", parent_context_id: "personal", waits_only_for_reply: false, ...extra,
  });
  const items = [
    workspace("Quiet"),
    workspace("Held", { paused: true, latest_run: { context_id: "Held", run_id: "parked", name: "Watch", admitted_at: 30, phase: "waiting" as const } }),
  ];
  client.setQueryData(queryKeys.homeDirectory("local"), { observed_at: 40, items, home: [] });
  client.setQueryData(queryKeys.contextAttention("local"), { observed_at: 40, sources: items, pending_requests: [], alerts: [], failed_runs: [], submissions: [] });
  const container = document.createElement("div"), root = createRoot(container);
  try {
    await act(async () => root.render(<QueryClientProvider client={client}><WorkspaceShellStoreProvider><PersonalHomeRoute onNavigate={vi.fn()} /></WorkspaceShellStoreProvider></QueryClientProvider>));
    await vi.waitFor(() => expect(container.querySelector("[data-home-block=paused]")?.textContent).toContain("Held desk"), untilObserved);
    const paused = container.querySelector("[data-home-block=paused]");
    expect(paused?.textContent).toContain(t("personal.homeNow.blocks.paused"));
    expect(paused?.textContent).toContain(t("personal.agentLine.paused"));
    expect(paused?.querySelector(".status-dot")?.classList.contains("is-wait")).toBe(true);
    expect(container.querySelector("[data-home-block=idle]")?.textContent).not.toContain("Held desk");
  } finally { await act(async () => root.unmount()); client.clear(); setLocale(previousLocale); }
});

it("reads a Chinese interval schedule naturally under Next", async () => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  const previousLocale = getLocale();
  setLocale(Locale.ZH_CN);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } });
  const items: DashboardContextDirectoryItemViewOutput[] = [{
    context_id: "Ticker", title: "定时器", goal: "每 45 秒提醒", revision: 1, lifecycle: "open", layer: "workspace", availability: "available", parent_context_id: "personal", waits_only_for_reply: false,
    latest_run: { context_id: "Ticker", run_id: "tick", name: "Tick", admitted_at: 20, phase: "waiting" }, next_timer_fire_at: 300,
  }];
  const totals = { active_seconds: 1, step_count: 1, input_tokens: 0, output_tokens: 0, cost: 0, cost_basis: "billed", received_count: 0, answered_count: 0 };
  client.setQueryData(queryKeys.homeDirectory("local"), { observed_at: 20, items, home: [{
    context_id: "Ticker", updated_at: 20, totals, working: false, work: null,
    triggers: [{ event_id: "tick", source_message_id: "registered", next_fire_at: 300, source: { kind: "timer", schedule: "every", seconds: 45, max_fires: null } }],
  }] });
  client.setQueryData(queryKeys.contextAttention("local"), { observed_at: 20, sources: items, pending_requests: [], alerts: [], failed_runs: [], submissions: [] });
  const container = document.createElement("div"), root = createRoot(container);
  try {
    await act(async () => root.render(<QueryClientProvider client={client}><WorkspaceShellStoreProvider><PersonalHomeRoute onNavigate={vi.fn()} /></WorkspaceShellStoreProvider></QueryClientProvider>));
    await vi.waitFor(() => expect(container.querySelector("[data-home-block=next] li")).not.toBeNull(), untilObserved);
    expect(container.querySelector("[data-home-block=next] li")?.textContent).toContain("每 45 秒");
  } finally { await act(async () => root.unmount()); client.clear(); setLocale(previousLocale); }
});
