// @vitest-environment jsdom
//
// One document, one query string, one writer.
//
// The observability surface is a native whole-slot surface: it renders in the
// same document as the workspace and shares its URL. This file drives both
// halves at once and asks only who writes that URL — the real `AppShell` with
// its hydration and its store-to-URL write-back, the real `PerduraAppShell` whole
// overlay that mounts the surface, the real workspace store, the real
// `writeWorkspaceUrl` and the real `window.history`. A suite that stubbed
// either half would record calls and observe none of the disagreement, because
// the disagreement only exists where two writers meet.
//
// Only what the two surfaces fetch is stubbed. The observability data layer is
// a single module, so the rail below lists a real Context and the reader's click on
// it is a real move through the surface's own scope state.

import { act, type ReactNode } from "react";
import { createRoot, type Root } from "react-dom/client";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { WorkspaceShellStoreProvider } from "@/app/workspaceShellStore";
import { useWorkspaceStore } from "@/app/workspaceStore";
import {
  buildWorkspaceSearch,
  readWorkspaceUrlSnapshot,
} from "@/app/workspaceUrlState";
import { AppShell } from "@/shell/AppShell";
import type { DashboardContextDirectoryItemViewOutput } from "@/generated/ui/schemas";

declare global {
  var IS_REACT_ACT_ENVIRONMENT: boolean | undefined;
}

globalThis.IS_REACT_ACT_ENVIRONMENT = true;


const fixtures = vi.hoisted(() => {
  const inspectedContext: DashboardContextDirectoryItemViewOutput = { waits_only_for_reply: false, layer: "workspace", context_id: "context-under-inspection", title: "Context under inspection", instructions: "Inspection", availability: "available", lifecycle: "open", parent_context_id: null, revision: 1, failed_inference_count: 0, pending_request_count: 0 };

  return { contexts: [inspectedContext] };
});

vi.mock("@/app/providers", () => ({
  useAppServices: () => ({
    api: { rootUrl: () => "http://127.0.0.1:8000" },
    runtime: { mode: "web-browser" },
  }),
}));

vi.mock("@/app/useProductUpdateSummary", () => ({
  useProductUpdateSummary: () => ({ data: undefined }),
}));

vi.mock("@/app/centerPages", async () => {
  const { ObservabilityRouteView } = await import("./ObservabilityRouteView");
  return { resolveBuiltinCenterPage: () => ({ component: ObservabilityRouteView, preload: () => Promise.resolve() }) };
});
vi.mock("@/shell/PersonalProductShell", () => ({ PersonalProductShell: ({ children }: { children: ReactNode }) => <>{children}</> }));


vi.mock("@/app/DesktopRuntimeGate", () => ({
  DesktopRuntimeGate: ({ children }: { children: ReactNode }) => <>{children}</>,
}));

vi.mock("@/app/ClientConnectionGate", () => ({
  ClientConnectionGate: ({ children }: { children: ReactNode }) => <>{children}</>,
}));

vi.mock("@/app/SetupRouteGate", () => ({
  SetupRouteGate: ({ children }: { children: ReactNode }) => <>{children}</>,
}));

vi.mock("@/domains/setup/setupStatusQuery", () => ({
  useSetupStatusQuery: () => ({ data: { phase: "complete" } }),
}));

vi.mock("@/app/NativeInteractionNotifications", () => ({ NativeInteractionNotificationConnections: () => null }));
vi.mock("@/app/noticeStore", () => ({
  NoticeStoreProvider: ({ children }: { children: ReactNode }) => <>{children}</>,
  useNoticeStore: () => ({ pushNotice: vi.fn() }),
}));

vi.mock("@/domains/workbench/WorkbenchWorkspaceContext", () => ({
  WorkbenchWorkspaceDialogs: () => null,
  WorkbenchWorkspaceProvider: ({ children }: { children: ReactNode }) => <>{children}</>,
}));

vi.mock("@/domains/workbench/InspectorDetailLayer", () => ({
  InspectorDetailLayer: () => null,
}));

vi.mock("@/shell/DialogLayer", () => ({ DialogLayer: () => null }));
vi.mock("@/shell/NoticeOverlay", () => ({ NoticeOverlay: () => null }));
vi.mock("@/shell/SidebarNav", () => ({ SidebarNav: () => <div>Sidebar</div> }));
vi.mock("@/shell/OverlayStack", () => ({ ContextPreviewLayer: () => null }));
vi.mock("@/shell/ProductUpdateDialog", () => ({ ProductUpdateDialog: () => null }));
vi.mock("@/dashboard/DashboardFrame", () => ({
  DashboardFrame: ({ title }: { title: string }) => <div>{title}</div>,
}));

// The surface's whole data layer is one module. The Contexts read resolves, so the
// rail draws a row a reader can actually click; every other read is left
// pending and draws its own loading state, because none of them takes part in
// the decision this file guards.
const pendingRead = {
  data: undefined,
  error: null,
  isError: false,
  isLoading: true,
  status: "pending",
} as const;

const settledContexts = {
  data: fixtures.contexts,
  error: null,
  isError: false,
  isLoading: false,
  status: "success",
} as const;

vi.mock("@/domains/observability/observabilityQueries", () => ({
  useObservabilityConnectionId: () => "backend-a",
  useRuntimeHealthQuery: () => pendingRead,
  useSystemSummaryQuery: () => pendingRead,
  useAttentionQuery: () => pendingRead,
  useUsageQuery: () => pendingRead,
  useTracesQuery: () => pendingRead,
  useTraceDetailQuery: () => pendingRead,
  useContextObservabilityQuery: () => pendingRead,
  useRunObservabilityQuery: () => pendingRead,
  useObservabilityContextsQuery: () => settledContexts,
  useObservabilityContextRunsQuery: () => pendingRead,
  useCodeRunTranscriptQuery: () => pendingRead,
}));

vi.mock("@/infra/query/useInstanceProjectionChanges", () => ({
  useInstanceProjectionChanges: () => undefined,
}));

class TestResizeObserver implements ResizeObserver {
  observe() {}
  unobserve() {}
  disconnect() {}
}

let mounted: { container: HTMLElement; root: Root } | null = null;

async function mount(): Promise<HTMLElement> {
  const container = document.createElement("div");
  document.body.appendChild(container);
  const root = createRoot(container);
  mounted = { container, root };
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  await act(async () => {
    root.render(
      <QueryClientProvider client={queryClient}>

          <WorkspaceShellStoreProvider>
            <AppShell />
          </WorkspaceShellStoreProvider>

      </QueryClientProvider>,
    );
  });
  // The native whole surface is a lazy import; let its chunk resolve and paint.
  await act(async () => {
    await import("./ObservabilityRouteView");
  });
  return container;
}

// The query string states a workspace snapshot and nothing else: rendering the
// snapshot that is in it reproduces it exactly. A parameter no snapshot field
// names rides along and breaks this equality, which is what a second writer of
// the same URL looks like from outside.
function urlStatesOnlyTheWorkspaceSnapshot(): boolean {
  const search = window.location.search;
  return search === buildWorkspaceSearch(readWorkspaceUrlSnapshot(search, "settings"));
}

// What the surface says the reader is looking at: one segment is the backend,
// two is a Context inside it. Read from the surface's own breadcrumb rather than
// from its scope state, so the assertion survives any restatement of that state.
function breadcrumbTrail(container: HTMLElement): string[] {
  return [...container.querySelectorAll<HTMLElement>(".perdura-breadcrumb__value")].map(
    (segment) => segment.textContent ?? "",
  );
}

function railRow(container: HTMLElement, name: string): HTMLElement {
  const row = [...container.querySelectorAll<HTMLElement>(".observability-rail-row")].find(
    (candidate) => candidate.textContent?.includes(name) === true,
  );
  if (row === undefined) {
    throw new Error(`The observability rail did not draw a row for '${name}'.`);
  }
  return row;
}

describe("The observability surface's scope and the URL the workspace writes", () => {
  beforeEach(() => {
    globalThis.ResizeObserver = TestResizeObserver;
    window.history.replaceState(
      null,
      "",
      "/?center=settings&section=diagnostics",
    );
    act(() => {
      useWorkspaceStore.setState({ activeCenterKind: "settings", selectedContextTarget: null, selectedContextPage: "progress", contextFocus: null, searchQuery: "", selectedSettingsSection: "diagnostics", selectedPluginTarget: null });
    });
  });

  afterEach(async () => {
    if (mounted !== null) {
      const { container, root } = mounted;
      mounted = null;
      await act(async () => root.unmount());
      container.remove();
    }
    document.body.innerHTML = "";
    window.history.replaceState(null, "", "/");
  });

  it("writes no URL of its own when the reader moves inside it", async () => {
    const container = await mount();
    expect(urlStatesOnlyTheWorkspaceSnapshot()).toBe(true);
    const workspaceUrl = window.location.search;

    // A real move inside the surface: the reader picks a Context in its rail.
    await act(async () => {
      railRow(container, "Context under inspection").click();
    });

    // The surface moved.
    expect(breadcrumbTrail(container)).toEqual([
      expect.any(String),
      "Context under inspection",
    ]);
    // And it moved without writing the URL. The query string is still exactly
    // the workspace snapshot's own rendering, unchanged.
    expect(window.location.search).toBe(workspaceUrl);
    expect(urlStatesOnlyTheWorkspaceSnapshot()).toBe(true);
  });

  it("keeps what it is showing when the workspace writes the URL", async () => {
    const container = await mount();
    await act(async () => {
      railRow(container, "Context under inspection").click();
    });

    // A workspace-side reconciliation, not a navigation: `AppShell` writes the
    // whole snapshot back on any store change. It is the sole writer, so it
    // writes the whole query string — and there is nothing of the surface's in
    // it to take away.
    await act(async () => {
      useWorkspaceStore.setState({ searchOpen: true, searchQuery: "under-review" });
    });

    expect(window.location.search).toContain("q=under-review");
    expect(urlStatesOnlyTheWorkspaceSnapshot()).toBe(true);
    expect(breadcrumbTrail(container)).toEqual([
      expect.any(String),
      "Context under inspection",
    ]);
  });

  it("opens at Instance scope from a link that still carries the retired parameters", async () => {
    window.history.replaceState(
      null,
      "",
      "/?center=settings&section=diagnostics&obs_context=context-under-inspection",
    );
    const container = await mount();

    // The surface's scope is its own component state and is not addressable, so
    // a stale link names no Context in it — and the parameter it carries names
    // nothing to any writer of this URL either.
    expect(breadcrumbTrail(container)).toHaveLength(1);
    expect(urlStatesOnlyTheWorkspaceSnapshot()).toBe(true);
  });
});
