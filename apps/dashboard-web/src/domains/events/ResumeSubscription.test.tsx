// @vitest-environment jsdom
import { untilObserved } from "@/__tests__/observedUpdate";
import { createDashboardTestFetch } from "@/__tests__/dashboardTestFetch";
import { act, type ReactNode } from "react";
import { createRoot } from "react-dom/client";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, expect, it, vi } from "vitest";
import { createApiClient } from "@/infra/platform/apiClient";
import { t } from "@/infra/i18n/t";
import { ContextEventDetail } from "./ContextEventDetail";
import { ContextTriggersRoute } from "./ContextTriggersRoute";

vi.mock("@/app/useConnectionApi", () => ({ useConnectionApi: () => ({ api: createApiClient("https://events") }) }));
afterEach(() => vi.unstubAllGlobals());

const target = { connectionId: "remote", contextId: "owner", inferenceId: null };
const pausedRule = { owner_context_id: "owner", event_id: "check", origin: "agent", name: "Inbox check", registered_at: 100, status: "paused", source_runtime: "ready", fire_count: 3, next_fire_at: null, last_fired_at: 1786000300, pause_reason: "consecutive_failures", pause_error: "ValueError: no vault", action: { name: "check_inbox", code: "async def check_inbox(event):\n    pass" }, notify: "on_failure", source: { kind: "timer", schedule: "every", seconds: 900, max_fires: 96 } };

/** A Host whose one rule is paused until a resume request arrives. */
function pausedHost() {
  let rule: Record<string, unknown> = pausedRule;
  const resumed: string[] = [];
  vi.stubGlobal("fetch", createDashboardTestFetch(vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    if (url.endsWith("/events/check/resume") && init?.method === "POST") {
      resumed.push(url);
      rule = { ...rule, status: "active", pause_reason: null, next_fire_at: 1786001200 };
      return Response.json({ status: "active", context_id: "owner", event_id: "check" });
    }
    return Response.json(url.includes("/activity") ? [] : [rule]);
  })));
  return resumed;
}

async function mount(node: ReactNode) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const app = document.createElement("div"); const background = document.createElement("div"); const container = document.createElement("div"); container.id = "dialog-layer-root"; app.append(background, container); document.body.append(app);
  const root = createRoot(background);
  await act(async () => root.render(<QueryClientProvider client={client}>{node}</QueryClientProvider>));
  return { app, container: app, unmount: async () => { await act(async () => root.unmount()); client.clear(); app.remove(); } };
}

const resumeButton = (scope: ParentNode) => [...scope.querySelectorAll<HTMLButtonElement>("button")].find((button) => button.textContent === t("events.row.resume"));

it("resumes a paused subscription from its row in the subscription list", async () => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  const resumed = pausedHost();
  const view = await mount(<ContextTriggersRoute target={target} onNavigate={vi.fn()} />);
  try {
    await act(async () => { await vi.waitFor(() => expect(view.container.querySelector('.trigger-rule[data-event-id="check"]')).not.toBeNull(), untilObserved); });
    const row = view.container.querySelector<HTMLElement>('.trigger-rule[data-event-id="check"]')!;
    expect(row.querySelector(".trigger-rule-facts")?.textContent).toContain(t("events.pauseReason.consecutive_failures"));
    await act(async () => resumeButton(row)?.click());
    await act(async () => { await vi.waitFor(() => expect(view.container.querySelector(".trigger-rule-facts")?.textContent).toContain(t("events.subscriptionStatus.active")), untilObserved); });
    expect(resumed).toEqual(["https://events/ui-api/v1/contexts/owner/events/check/resume"]);
    expect(resumeButton(view.container)).toBeUndefined();
    expect(view.container.querySelector(".trigger-rule-facts")?.textContent).not.toContain(t("events.pauseReason.consecutive_failures"));
  } finally { await view.unmount(); }
});

it("resumes a paused subscription from its detail", async () => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  const resumed = pausedHost();
  const view = await mount(<ContextEventDetail target={target} eventId="check" activityId={null} onNavigate={vi.fn()} onClose={vi.fn()} />);
  try {
    await act(async () => { await vi.waitFor(() => expect(resumeButton(view.container)).toBeDefined(), untilObserved); });
    expect(view.container.querySelector(".personal-event-status")?.textContent).toContain(t("events.subscriptionStatus.paused"));
    await act(async () => resumeButton(view.container)?.click());
    await act(async () => { await vi.waitFor(() => expect(view.container.querySelector(".personal-event-status")?.textContent).toContain(t("events.subscriptionStatus.active")), untilObserved); });
    expect(resumed).toEqual(["https://events/ui-api/v1/contexts/owner/events/check/resume"]);
    expect(resumeButton(view.container)).toBeUndefined();
    expect([...view.container.querySelectorAll("button")].some((button) => button.textContent === t("events.row.stopTrigger"))).toBe(true);
  } finally { await view.unmount(); }
});
