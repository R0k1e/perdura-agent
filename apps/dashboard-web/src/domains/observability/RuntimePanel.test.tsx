// @vitest-environment jsdom

import { act } from "react";
import { createRoot } from "react-dom/client";
import type { UseQueryResult } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { untilObserved } from "@/__tests__/observedUpdate";
import { dashboardDiagnosticsSystem } from "@/generated/ui/client";
import { getLocale, Locale, setLocale } from "@/infra/i18n/locale";
import recorded from "./fixtures/system-diagnostics.json";
import { ContextsRailPane } from "./ContextsRailPane";
import { RuntimePanel } from "./RuntimePanel";
import type {
  DashboardContextDirectoryItemViewOutput,
  DashboardHealthReportViewOutput,
  RuntimeStatsViewOutput,
} from "@/generated/ui/schemas";

declare global {
  var IS_REACT_ACT_ENVIRONMENT: boolean | undefined;
}

function successQuery<T>(data: T): UseQueryResult<T> {
  return {
    status: "success",
    data,
    error: null,
    isError: false,
    isPending: false,
    isSuccess: true,
    isFetching: false,
  } as UseQueryResult<T>;
}

const stats: RuntimeStatsViewOutput = {
  contexts: { open: 0, closed: 0, total: 0 },
  process: {
    agents_rss_bytes: 0,
    cpu_percent: 0,
    pid: 1,
    rss_bytes: 0,
    system_total_bytes: 0,
    vms_bytes: 0,
  },
  process_boundary: {
    degradation_code: null,
    isolation_released: false,
    mode: "workspace-write",
    guarantees: [],
    kind: "seatbelt",
    file_enforcement: "strict",
  },
  steps: { active_today: 0, total: 0 },
  runs: { running: 0, suspended: 0, total: 0 },
  storage: {
    state_bytes: { bytes: 0, sampled_at: "2026-08-10T09:00:00Z", unavailable_reason: null },
    cache_roots: [],
    shared_task_environment_bytes: { bytes: 0, sampled_at: "2026-08-10T09:00:00Z", unavailable_reason: null },
  },
  startup: {
    duration_ns: 3_400_000_000,
    phases: [
      {
        name: "config_load",
        duration_ns: 12_000,
        start_ns: 1,
        end_ns: 12_001,
      },
      {
        name: "http_ready",
        duration_ns: 2_500_000,
        start_ns: 12_001,
        end_ns: 2_512_001,
      },
    ],
  },
  timestamp: "2026-08-10T09:00:00Z",
  uptime_seconds: 10,
};

const health: DashboardHealthReportViewOutput = {
  profile: "quick",
  status: "ok",
  items: [],
};

describe("RuntimePanel", () => {
  beforeEach(() => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  });

  afterEach(() => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = false;
    document.body.replaceChildren();
  });

  it("renders recorded startup phase durations", async () => {
    const container = document.createElement("div");
    document.body.append(container);
    const root = createRoot(container);
    await act(async () => {
      root.render(
        <RuntimePanel
          healthQuery={successQuery(health)}
          statsQuery={successQuery(stats)}
        />,
      );
    });
    expect(container.textContent).toContain("3.40s");
    expect(container.textContent).toContain("12µs");
    expect(container.textContent).toContain("2.5ms");
    expect(container.textContent).toContain("Config load");
    expect(container.textContent).toContain("HTTP ready");
    await act(async () => root.unmount());
  });
});

 it("decodes the recorded successful HTTP response before rendering metrics", async () => {
  const data = await dashboardDiagnosticsSystem({}, async () => new Response(JSON.stringify(recorded), { headers: { "Content-Type": "application/json" } }));
  const container = document.createElement("div");
  const root = createRoot(container);
  try {
    await act(async () => root.render(<RuntimePanel healthQuery={successQuery(health)} statsQuery={successQuery(data)} />));
    expect(container.querySelectorAll(".metric").length).toBeGreaterThan(10);
    expect(container.querySelectorAll(".error-state")).toHaveLength(0);
  } finally { await act(async () => root.unmount()); }
 });

it.each([-1, 1.5])("rejects invalid epoch nanoseconds %s at the HTTP decoder", async start => {
  const body = {...recorded,startup:{...recorded.startup,phases:[{...recorded.startup.phases[0],start_ns:start}]}};
  await expect(dashboardDiagnosticsSystem({}, async () => Response.json(body))).rejects.toThrow();
});

it("words every state, tier and label of the inventory in Chinese, leaving only identifiers and names", async () => {
  const initial = getLocale();
  setLocale(Locale.ZH_CN);
  const container = document.createElement("div");
  const root = createRoot(container);
  try {
    const data = await dashboardDiagnosticsSystem({}, async () => Response.json(recorded));
    const report: DashboardHealthReportViewOutput = {
      profile: "quick",
      status: "ok",
      items: [
        { id: "runtime.lifecycle", title: "Runtime lifecycle", status: "ok", message: "Resident runtime state is available.", guide: "", code: null, requires_sudo: false },
        { id: "config.default", title: "Default configuration", status: "ok", message: "Package default config is readable.", guide: "", code: null, requires_sudo: false },
      ],
    };
    const context = (id: string, title: string, lifecycle: "open" | "closed" | null, availability: "available" | "unavailable") =>
      ({ context_id: id, title, instructions: null, lifecycle, availability, layer: "workspace", parent_context_id: null, revision: 1, waits_only_for_reply: false }) as DashboardContextDirectoryItemViewOutput;
    const contexts = [context("ctx-open", "Supplier review", "open", "available"), context("ctx-closed", "Release notes", "closed", "available"), context("ctx-lost", "Imported pages", null, "unavailable")];
    const names = contexts.map((entry) => entry.title ?? "");
    await act(async () => root.render(<>
      <RuntimePanel healthQuery={successQuery(report)} statsQuery={successQuery(data)} />
      <ContextsRailPane attention={[]} onSelectContext={() => undefined} query={successQuery(contexts)} selectedContextId={null} />
    </>));
    await vi.waitFor(() => expect(container.querySelectorAll(".observability-rail-row")).toHaveLength(3), untilObserved);
    for (const identifier of container.querySelectorAll("code")) identifier.remove();
    let shown = container.textContent ?? "";
    for (const name of names) shown = shown.replaceAll(name, "");
    // Product and protocol names and byte unit symbols are names, not words to translate.
    shown = shown.replace(/\b(?:HTTP|Python|Seatbelt|Bubblewrap|[KMG]?B)\b/g, "");
    // The glossary keeps the technical term Step on technical evidence; a tile's
    // label runs into its figure in the text, so it is removed without word bounds.
    shown = shown.replaceAll("Step", "");
    expect(shown.match(/[A-Za-z]+/g) ?? []).toEqual([]);
  } finally {
    await act(async () => root.unmount());
    setLocale(initial);
  }
});
