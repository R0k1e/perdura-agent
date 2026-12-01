// @vitest-environment jsdom

import { renderToStaticMarkup } from "react-dom/server";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { ClientConnectionGate } from "./ClientConnectionGate";

const checkHealthMock = vi.fn(async (
  _payload: unknown,
  _options: unknown,
  _fetchFn: unknown,
) => ({
  profile: "startup",
  status: "failed",
  items: [],
}));
const commitWorkspaceSnapshotMock = vi.fn();
const addRemoteConnectionMock = vi.fn();
const removeConnectionMock = vi.fn();

let workspaceRouteState = {
  activeCenterKind: "workbench",
  selectedSettingsSection: "about",
};
let activeConnectionState: { apiBaseUrl: string } | null = {
  apiBaseUrl: "http://remote-host:8000",
};

vi.mock("@/app/providers", () => ({
  useAppServices: () => ({
    api: {
      rootUrl: () => "http://remote-host:8000",
      url: (path: string) => path,
      fetch: vi.fn(),
    },
    runtime: {
      mode: "mobile-app",
    },
  }),
}));

vi.mock("@/app/clientConnectionState", () => ({
  useClientConnectionState: () => ({
    activeConnection: activeConnectionState,
    addRemoteConnection: addRemoteConnectionMock,
    removeConnection: removeConnectionMock,
  }),
}));

vi.mock("@/app/useWorkspaceNavigation", () => ({
  useWorkspaceNavigation: () => ({
    commitWorkspaceSnapshot: commitWorkspaceSnapshotMock,
    snapshotFromWorkspace: () => ({ center: "workbench" }),
  }),
}));

vi.mock("@/app/workspaceStore", () => ({
  useWorkspaceStore: () => workspaceRouteState,
}));

vi.mock("@/infra/platform/connectionBook", () => ({
  hasConfiguredConnection: (connection: { apiBaseUrl?: string } | null) =>
    Boolean(connection?.apiBaseUrl),
}));

vi.mock("@/primitives/LoadingIndicator", () => ({
  LoadingIndicator: ({ label }: { label: string }) => <div>{label}</div>,
}));

vi.mock("@/generated/ui/client", () => ({
  checkHealthUiApiV1HealthCheckPost: (
    payload: unknown,
    options: unknown,
    fetchFn: unknown,
  ) => checkHealthMock(payload, options, fetchFn),
}));

vi.mock("@tanstack/react-query", () => ({
  useQuery: (options: {
    queryFn: () => Promise<unknown>;
  }) => {
    void options.queryFn();
    return {
      data: { profile: "startup", status: "failed", items: [] },
      isLoading: false,
      isError: false,
      error: null,
      refetch: async () => undefined,
    };
  },
}));

describe("ClientConnectionGate", () => {
  beforeEach(() => {
    checkHealthMock.mockClear();
    commitWorkspaceSnapshotMock.mockClear();
    addRemoteConnectionMock.mockClear();
    removeConnectionMock.mockClear();
    workspaceRouteState = {
      activeCenterKind: "workbench",
      selectedSettingsSection: "about",
    };
    activeConnectionState = { apiBaseUrl: "http://remote-host:8000" };
  });

  it("gates the main mobile shell on startup health", () => {
    const markup = renderToStaticMarkup(
      <ClientConnectionGate>
        <div>main app content</div>
      </ClientConnectionGate>,
    );

    expect(checkHealthMock).toHaveBeenCalledWith(
      { profile: "startup" },
      undefined,
      expect.any(Function),
    );
    expect(markup).toContain("Remote service is not ready.");
    expect(markup).toContain("Replace backend");
    expect(markup).not.toContain("main app content");
  });

  it("shows URL onboarding before any mobile health request", () => {
    activeConnectionState = null;

    const markup = renderToStaticMarkup(
      <ClientConnectionGate>
        <div>backend settings content</div>
      </ClientConnectionGate>,
    );

    expect(checkHealthMock).not.toHaveBeenCalled();
    expect(markup).toContain("Choose the device you want to connect");
    expect(markup).toContain("iPhone / iPad");
    expect(markup).toContain("Android");
    expect(markup).toContain("not excluded from the tunnel");
    expect(markup).not.toContain("Tailscale Serve URL");
    expect(markup).not.toContain("perdura-mobile-origin");
  });
});
