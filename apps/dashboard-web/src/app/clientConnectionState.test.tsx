// @vitest-environment jsdom

import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { setApiCredential } from "@/infra/platform/apiCredentials";
import type { ClientRegistry } from "@/infra/platform/apiClient";
import type { PlatformRuntime } from "@/infra/platform/runtime";
import {
  ClientConnectionStateProvider,
  useClientConnectionState,
} from "./clientConnectionState";

const readBackendSectionMock = vi.fn();
const checkHealthMock = vi.fn();

vi.mock("@/generated/ui/client", () => ({
  checkHealthUiApiV1HealthCheckPost: (...args: unknown[]) =>
    checkHealthMock(...args),
  readBackendSectionEndpointUiApiV1BackendSectionGet: (...args: unknown[]) =>
    readBackendSectionMock(...args),
}));

declare global {
  var IS_REACT_ACT_ENVIRONMENT: boolean | undefined;
}

const clientRegistry: ClientRegistry = {
  clientFor() {
    return {
      rootUrl() {
        return "http://127.0.0.1:8000";
      },
      url(path: string) {
        return path;
      },
      fetch(input: RequestInfo | URL, init?: RequestInit) {
        return globalThis.fetch(input, init);
      },
    };
  },
};

const runtime: PlatformRuntime = {
  mode: "web-browser",
  openExternal() {},
};

function ConnectionStateProbe() {
  const {
    activeConnection,
    connectionBook,
    setActiveConnection,
  } = useClientConnectionState();
  return (
    <div>
      <span data-testid="active">{activeConnection?.id ?? "none"}</span>
      <span data-testid="enabled">
        {connectionBook.entries.map((entry) => entry.id).join(",")}
      </span>
      <button onClick={() => setActiveConnection("remote")} type="button">
        switch
      </button>
    </div>
  );
}

function RemoteConnectionProbe() {
  const { addRemoteConnection } = useClientConnectionState();
  return (
    <button
      onClick={() => {
        void addRemoteConnection(
          "https://backend.example-tailnet.ts.net",
        ).catch(() => undefined);
      }}
      type="button"
    >
      connect
    </button>
  );
}

describe("ClientConnectionStateProvider", () => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;

  beforeEach(() => {
    setApiCredential("http://127.0.0.1:8000", "candidate-token");
    window.localStorage.clear();
    checkHealthMock.mockReset();
    checkHealthMock.mockResolvedValue({
      profile: "startup",
      status: "ok",
      items: [],
    });
    readBackendSectionMock.mockReset();
    readBackendSectionMock.mockResolvedValue({
      surface_kind: "web-browser",
      access: {
        local_url: "http://127.0.0.1:8000/dashboard/ui",
        remote_url: "https://host.tailnet.ts.net/dashboard/ui",
        authorization_url: null,
        phase: "enabled",
        reason: { kind: "daemon-ready", detail: null },
        guide: [],
        primary_action: null,
      },
      diagnostics: { messages: [] },
      account_usage: {
        model_name: null,
        provider: null,
        supported: false,
        access_mode: "none",
        access_ready: false,
        title: "Account limits",
        plan: null,
        lines: [],
        error: null,
      },
    });
  });

  afterEach(() => setApiCredential("http://127.0.0.1:8000", null));

  it("does not persist a remote candidate before its backend contract validates", async () => {
    readBackendSectionMock.mockRejectedValueOnce(
      new Error("backend section is unavailable"),
    );
    const mobileRuntime: PlatformRuntime = {
      ...runtime,
      mode: "mobile-app",
    };
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);

    await act(async () => {
      root.render(
        <ClientConnectionStateProvider
          clientRegistry={clientRegistry}
          runtime={mobileRuntime}
        >
          <RemoteConnectionProbe />
        </ClientConnectionStateProvider>,
      );
    });

    const connect = container.querySelector("button");
    await act(async () => {
      connect?.click();
      await Promise.resolve();
    });

    expect(readBackendSectionMock).toHaveBeenCalledTimes(1);
    expect(window.localStorage.getItem("perdura.client.connections")).toBeNull();

    await act(async () => {
      root.unmount();
    });
    container.remove();
  });

  it("rejects a remote candidate whose startup health report is not ready", async () => {
    checkHealthMock.mockResolvedValueOnce({
      profile: "startup",
      status: "failed",
      items: [
        {
          name: "runtime",
          status: "failed",
          detail: "runtime is unavailable",
          duration_ms: 3,
        },
      ],
    });
    const mobileRuntime: PlatformRuntime = {
      ...runtime,
      mode: "mobile-app",
    };
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);

    await act(async () => {
      root.render(
        <ClientConnectionStateProvider
          clientRegistry={clientRegistry}
          runtime={mobileRuntime}
        >
          <RemoteConnectionProbe />
        </ClientConnectionStateProvider>,
      );
    });

    const connect = container.querySelector("button");
    await act(async () => {
      connect?.click();
      await Promise.resolve();
    });

    expect(readBackendSectionMock).not.toHaveBeenCalled();
    expect(window.localStorage.getItem("perdura.client.connections")).toBeNull();

    await act(async () => {
      root.unmount();
    });
    container.remove();
  });

  it("starts from the stored connections without asking a Host before sign-in", async () => {
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);

    await act(async () => {
      root.render(
        <ClientConnectionStateProvider
          clientRegistry={clientRegistry}
          runtime={runtime}
        >
          <ConnectionStateProbe />
        </ClientConnectionStateProvider>,
      );
    });

    expect(readBackendSectionMock).not.toHaveBeenCalled();
    expect(checkHealthMock).not.toHaveBeenCalled();
    expect(container.querySelector('[data-testid="active"]')?.textContent).toBe("local");
    expect(container.querySelector('[data-testid="enabled"]')?.textContent).toBe("local");

    await act(async () => {
      root.unmount();
    });
    container.remove();
  });
});
