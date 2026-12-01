import { createDashboardTestFetch } from "@/__tests__/dashboardTestFetch";
// @vitest-environment jsdom

// A connection row grades one backend's health. Nothing here is stubbed between
// the wire body and the DOM: the row's own api client decodes whatever the probe
// answered, so a backend that was reached and refused is told apart from one
// that could not be reached at all.

import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { createApiClient } from "@/infra/platform/apiClient";
import { useBackendSectionQuery } from "@/infra/query/backendSectionQuery";
import { DEMO_BACKEND_SECTIONS } from "./__tests__/backendSectionFixtures";
import { Locale, setLocale } from "@/infra/i18n/locale";
import { ConnectionsGroup } from "./BackendSection";

const api = createApiClient("http://backend.test");

vi.mock("@/app/providers", () => ({
  useAppServices: () => ({
    api,
    clientFor: () => api,
    runtime: {
      mode: "web-browser",
    },
  }),
}));

vi.mock("@/app/clientConnectionState", () => ({
  useClientConnectionState: () => ({
    addRemoteConnection: vi.fn(),
    connectionBook: {
      activeId: "remote",
      entries: [
        {
          id: "remote",
          kind: "remote",
          label: "Studio backend",
          apiBaseUrl: "http://backend.test",
        },
      ],
    },
    loading: false,
    removeConnection: vi.fn(),
    setActiveConnection: vi.fn(),
  }),
}));

vi.mock("@/infra/query/backendSectionQuery", () => ({
  useBackendSectionQuery: () => ({
    data: DEMO_BACKEND_SECTIONS.disabled,
    error: null,
    isLoading: false,
  }),
}));

vi.mock("@/app/useProductUpdateSummary", () => ({
  useProductUpdateSummary: () => ({
    data: undefined,
    error: null,
    isFetching: false,
    refetch: vi.fn(),
  }),
}));

vi.mock("@/app/workspaceShellStore", () => ({
  useWorkspaceShellStore: () => ({ setUpdateDialogOpen: vi.fn() }),
}));

vi.mock("qrcode", () => ({
  default: { toDataURL: vi.fn().mockResolvedValue("data:image/png;base64,qr") },
}));

const BACKEND_SENTENCE = "health probe requires an operator session";
const REQUEST_ID = "req-health-403";

function refuseWithProblem(): void {
  globalThis.fetch = createDashboardTestFetch(vi.fn(
    async () =>
      new Response(
        JSON.stringify({
          detail: {
            code: "forbidden",
            detail: null,
            message: BACKEND_SENTENCE,
            request_id: REQUEST_ID,
          },
        }),
        { status: 403, headers: { "content-type": "application/json" } },
      ),
  ));
}

function failToReach(): void {
  globalThis.fetch = createDashboardTestFetch(vi.fn(async () => {
    throw new TypeError("Failed to fetch");
  }));
}

function ConnectionsGroupHarness() {
  const sectionQuery = useBackendSectionQuery();
  return (
    <ConnectionsGroup
      anchorId="settings-group-connections"
      sectionQuery={sectionQuery}
      title="Connections"
    />
  );
}

async function mountConnections(): Promise<{
  container: HTMLElement;
  unmount: () => Promise<void>;
}> {
  const container = document.createElement("div");
  document.body.appendChild(container);
  const root = createRoot(container);
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  await act(async () => {
    root.render(
      <QueryClientProvider client={queryClient}>
        <ConnectionsGroupHarness />
      </QueryClientProvider>,
    );
  });
  for (let flush = 0; flush < 3; flush += 1) {
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 0));
    });
  }
  return {
    container,
    unmount: async (): Promise<void> => {
      await unmountRoot(root);
    },
  };
}

async function unmountRoot(root: Root): Promise<void> {
  await act(async () => root.unmount());
}

const originalFetch = globalThis.fetch;

beforeEach(() => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
});

afterEach(() => {
  globalThis.fetch = originalFetch;
  document.body.innerHTML = "";
  setLocale(Locale.EN);
});

describe("a backend that answered is not reported as unreachable", () => {
  it("states the refusal's kind instead of a transport verdict", async () => {
    refuseWithProblem();
    const { container, unmount } = await mountConnections();

    expect(container.querySelector(".failure-note__statement")?.textContent).toBe(
      "You are not allowed to do this.",
    );
    expect(container.querySelector(".connection-status")?.textContent).toBe(
      "Check failed",
    );

    const addressDetails = container.querySelector<HTMLDetailsElement>(".connection-row-details");
    expect(addressDetails?.open).toBe(false);
    expect(addressDetails?.querySelector("code")?.textContent).toBe("http://backend.test");
    expect(container.querySelector(".connection-status")?.closest("details")).toBeNull();
    expect(container.querySelector(".failure-note__statement")?.closest("details")).toBeNull();
    await unmount();
  });

  it("cites the request id the refusal carried", async () => {
    refuseWithProblem();
    const { container, unmount } = await mountConnections();

    expect(container.querySelector(".failure-note__request-id")?.textContent).toBe(
      REQUEST_ID,
    );
    expect(container.querySelector(".failure-note__origin .failure-note__origin-text")?.textContent).toBe(
      BACKEND_SENTENCE,
    );

    await unmount();
  });

  it("states the refusal in the reader's language", async () => {
    refuseWithProblem();
    setLocale(Locale.ZH_CN);
    const { container, unmount } = await mountConnections();

    expect(container.querySelector(".failure-note__statement")?.textContent).toBe(
      "你没有执行这个操作的权限。",
    );

    await unmount();
  });
});

describe("a backend that could not be reached still reports exactly that", () => {
  it("keeps the unreachable verdict and invents no kind or request id", async () => {
    failToReach();
    const { container, unmount } = await mountConnections();

    expect(container.querySelector(".connection-status")?.textContent).toBe(
      "Unreachable",
    );
    expect(container.querySelector(".failure-note__request-id")).toBeNull();
    expect(container.querySelector(".failure-note__origin-text")).toBeNull();

    await unmount();
  });
});
