// @vitest-environment jsdom

import { renderToStaticMarkup } from "react-dom/server";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { DesktopRuntimeGate } from "./DesktopRuntimeGate";

const checkHealthMock = vi.fn(async (
  _payload: unknown,
  _options: unknown,
  _fetchFn: unknown,
) => ({
  profile: "startup",
  status: "failed",
  items: [],
}));

let queryState:
  | {
      data?: { profile: string; status: string; items: Array<unknown> };
      isLoading?: boolean;
      isPending?: boolean;
      isError?: boolean;
      error?: Error | null;
      refetch?: () => Promise<void>;
    }
  | undefined;
let activeConnectionKind = "local";

vi.mock("@/app/providers", () => ({
  useAppServices: () => ({
    api: {
      rootUrl: () => "http://127.0.0.1:8000",
      url: (path: string) => path,
      fetch: vi.fn(),
    },
    runtime: {
      mode: "desktop-app",
    },
  }),
}));

type RuntimeStatus = {
  refusal: { kind: "translocated" | "version_mismatch"; command: string } | null;
  exit: { code: number | null; signal: number | null } | null;
  output: Array<{ stream: "stdout" | "stderr"; message: string }>;
  attachedOrigin?: string | null;
};

let runtimeStatus: RuntimeStatus;

vi.mock("@/app/clientConnectionState", () => ({
  useClientConnectionState: () => ({
    desktopRuntimeStatus: runtimeStatus,
    addRemoteConnection: vi.fn(async () => undefined),
    activeConnection: {
      apiBaseUrl:
        activeConnectionKind === "local"
          ? ""
          : "https://backend.example-tailnet.ts.net",
      id: activeConnectionKind,
      kind: activeConnectionKind,
      label: activeConnectionKind,
    },
  }),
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

let lastQueryRetry: unknown;

vi.mock("@tanstack/react-query", () => ({
  useQuery: (options: {
    queryFn: () => Promise<unknown>;
    retry?: unknown;
  }) => {
    lastQueryRetry = options.retry;
    void options.queryFn();
    return {
      data: queryState?.data,
      isLoading: queryState?.isLoading ?? false,
      isPending: queryState?.isPending ?? false,
      isError: queryState?.isError ?? false,
      error: queryState?.error ?? null,
      refetch: queryState?.refetch ?? (async () => undefined),
    };
  },
}));

describe("DesktopRuntimeGate", () => {
  beforeEach(() => {
    checkHealthMock.mockClear();
    activeConnectionKind = "local";
    runtimeStatus = { refusal: null, exit: null, output: [] };
    queryState = {
      data: { profile: "startup", status: "failed", items: [] },
      isLoading: false,
      isError: false,
      error: null,
    };
  });

  it("gates the desktop shell on startup health instead of quick health", () => {
    queryState = {
      data: undefined,
      isLoading: false,
      isError: true,
      error: new Error("Failed to fetch"),
    };

    const markup = renderToStaticMarkup(
      <DesktopRuntimeGate>
        <div>main app content</div>
      </DesktopRuntimeGate>,
    );

    expect(checkHealthMock).toHaveBeenCalledWith(
      { profile: "startup" },
      undefined,
      expect.any(Function),
    );
    expect(markup).toContain("Local runtime did not become ready.");
    expect(markup).toContain("Choose the device you want to connect");
    expect(markup).toContain("Retry startup check");
    expect(markup).not.toContain("Tailscale Serve backend");
    expect(markup).not.toContain("desktop-remote-backend");
    expect(markup).not.toContain("main app content");
  });

  it("shows an allow-opening button instead of waiting when the shell refused to launch", () => {
    runtimeStatus = {
      refusal: {
        kind: "translocated",
        command: "",
      },
      exit: null,
      output: [],
    };

    const markup = renderToStaticMarkup(
      <DesktopRuntimeGate>
        <div>main app content</div>
      </DesktopRuntimeGate>,
    );

    expect(markup).toContain("Allow opening");
    expect(markup).not.toContain("xattr -dr com.apple.quarantine");
    expect(checkHealthMock).not.toHaveBeenCalled();
    expect(markup).not.toContain("main app content");
  });

  it("opens the dashboard when the shell attached to a running Host", () => {
    runtimeStatus = {
      refusal: null,
      exit: null,
      output: [],
      attachedOrigin: "http://127.0.0.1:8420",
    };
    queryState = {
      data: { profile: "startup", status: "ok", items: [] },
      isLoading: false,
      isError: false,
      error: null,
    };

    const markup = renderToStaticMarkup(
      <DesktopRuntimeGate>
        <div>main app content</div>
      </DesktopRuntimeGate>,
    );

    expect(markup).toContain("main app content");
    expect(markup).not.toContain("The local Perdura Runtime stopped.");
  });

  it("fails on its own Runtime's exit even when something answers health on the port", () => {
    queryState = {
      data: { profile: "startup", status: "ok", items: [] },
      isLoading: false,
      isError: false,
      error: null,
    };
    runtimeStatus = {
      refusal: null,
      exit: { code: 1, signal: null },
      output: [
        { stream: "stderr", message: "InstanceLockUnavailable: held by pid 4242" },
      ],
    };

    const markup = renderToStaticMarkup(
      <DesktopRuntimeGate>
        <div>main app content</div>
      </DesktopRuntimeGate>,
    );

    expect(markup).toContain("The local Perdura Runtime stopped.");
    expect(markup).toContain("Exit code 1");
    expect(markup).toContain("InstanceLockUnavailable: held by pid 4242");
    expect(markup).toContain("<pre");
    expect(markup).toContain("runtime-boot-stream");
    expect(markup).not.toContain("<small>stderr</small>");
    expect(markup).not.toContain("main app content");
  });

  it("keeps an early decode error in one scrollable transcript", () => {
    runtimeStatus = {
      refusal: null,
      exit: { code: 1, signal: null },
      output: [
        {
          stream: "stderr",
          message:
            "MessageLogDecodeFailed: patch.maintenance_interval_steps Extra inputs are not permitted",
        },
        ...Array.from({ length: 20 }, (_, index) => ({
          stream: "stderr" as const,
          message: `    | frame ${index}`,
        })),
        { stream: "stderr", message: "SystemExit: 3" },
      ],
    };

    const markup = renderToStaticMarkup(
      <DesktopRuntimeGate>
        <div>main app content</div>
      </DesktopRuntimeGate>,
    );

    expect(markup).toContain("MessageLogDecodeFailed");
    expect(markup).toContain("SystemExit: 3");
    expect(markup.match(/<pre/g)).toEqual(["<pre"]);
    expect(markup).not.toContain("<small>stderr</small>");
  });

  it("opens the dashboard for setup when its Runtime answers before a model is configured", () => {
    queryState = {
      data: {
        profile: "startup",
        status: "failed",
        items: [{ id: "model.config", status: "failed" }],
      },
      isLoading: false,
      isError: false,
      error: null,
    };

    const markup = renderToStaticMarkup(
      <DesktopRuntimeGate>
        <div>setup flow</div>
      </DesktopRuntimeGate>,
    );

    expect(markup).toContain("setup flow");
  });

  it("opens the dashboard once its own running Runtime is healthy", () => {
    queryState = {
      data: { profile: "startup", status: "ok", items: [] },
      isLoading: false,
      isError: false,
      error: null,
    };

    const markup = renderToStaticMarkup(
      <DesktopRuntimeGate>
        <div>main app content</div>
      </DesktopRuntimeGate>,
    );

    expect(markup).toContain("main app content");
  });

  it("keeps waiting for its own Runtime for as long as that Runtime has not exited", () => {
    queryState = { data: undefined, isLoading: true, isPending: true, isError: false, error: null };

    const markup = renderToStaticMarkup(
      <DesktopRuntimeGate>
        <div>main app content</div>
      </DesktopRuntimeGate>,
    );

    expect(markup).toContain("Starting local Perdura runtime");
    expect(lastQueryRetry).toBe(true);
  });

  it("keeps showing the starting screen while its health retries are paused", () => {
    // React Query pauses retries while the document is hidden: the query is
    // still pending, but no longer fetching.
    queryState = {
      data: undefined,
      isLoading: false,
      isPending: true,
      isError: false,
      error: null,
    };

    const markup = renderToStaticMarkup(
      <DesktopRuntimeGate>
        <div>main app content</div>
      </DesktopRuntimeGate>,
    );

    expect(markup).toContain("Starting local Perdura runtime");
  });

  it("does not gate a desktop that selected a validated remote backend", () => {
    activeConnectionKind = "remote";

    const markup = renderToStaticMarkup(
      <DesktopRuntimeGate>
        <div>remote app content</div>
      </DesktopRuntimeGate>,
    );

    expect(checkHealthMock).not.toHaveBeenCalled();
    expect(markup).toContain("remote app content");
  });
});
