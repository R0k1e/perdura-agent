// @vitest-environment jsdom

import { untilObserved } from "@/__tests__/observedUpdate";
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { DashboardFrame } from "./DashboardFrame";

const bridgeApiMock = vi.hoisted(() => ({
  bridgePortsCall: vi.fn(),
}));

vi.mock("@/generated/bridge/client", () => bridgeApiMock);

const openExternal = vi.hoisted(() => vi.fn());
vi.mock("@/infra/platform/runtime", () => ({ createPlatformRuntime: () => ({ mode: "browser", openExternal }) }));

const apiClientMock = vi.hoisted(() => ({
  fetch: (input: RequestInfo | URL, init?: RequestInit) =>
    globalThis.fetch(input, init),
  rootUrl: () => "http://main.example:8000",
  url: (path: string) => `http://main.example:8000${path}`,
}));

describe("DashboardFrame", () => {
  beforeEach(() => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    vi.clearAllMocks();
  });

  afterEach(() => {
    document.body.innerHTML = "";
  });

  it("renders the iframe sandbox with scripts, same-origin, and form submission only", async () => {
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);

    await act(async () => {
      root.render(
        <DashboardFrame
          api={apiClientMock}
          target={{ connectionId: "backend-a", contextId: "context-1", inferenceId: "run-1" }}
          dashboardId="job:job-1:overview"
          pluginName="job_calculator"
          contentRevision={1}
          src="http://ui.example:41234/bridge/v1/jobs/tok-1/job-1/plugins/job_calculator/dashboard/index.html"
          title="Overview"
          bridge={null}
          unavailable={null}
        />,
      );
    });

    const iframe = container.querySelector("iframe");
    expect(iframe?.getAttribute("sandbox")).toBe(
      "allow-scripts allow-same-origin allow-forms",
    );

    await act(async () => {
      root.unmount();
    });
  });

  it("opens an external link requested by its own frame and ignores other senders and schemes", async () => {
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);
    await act(async () => {
      root.render(
        <DashboardFrame
          api={apiClientMock}
          target={{ connectionId: "backend-a", contextId: "context-1", inferenceId: "run-1" }}
          dashboardId="job:job-1:overview"
          pluginName="job_calculator"
          contentRevision={1}
          src="/bridge/v1/jobs/tok-1/job-1/plugins/job_calculator/dashboard/index.html"
          title="Overview"
          bridge={null}
          unavailable={null}
        />,
      );
    });
    const frameWindow = (container.querySelector("iframe") as HTMLIFrameElement).contentWindow;
    const send = async (source: MessageEventSource | null, url: string) => {
      await act(async () => {
        window.dispatchEvent(new MessageEvent("message", { data: { type: "perdura.open-external", url }, source }));
      });
    };
    await send(frameWindow, "https://example.com/docs");
    expect(openExternal).toHaveBeenCalledExactlyOnceWith("https://example.com/docs");
    openExternal.mockClear();
    await send(frameWindow, "javascript:alert(1)");
    await send(frameWindow, "not a url");
    await send(window, "https://example.com/docs");
    await send(null, "https://example.com/docs");
    expect(openExternal).not.toHaveBeenCalled();
    await act(async () => {
      root.unmount();
    });
  });

  it("resolves a relative Plugin asset against the selected backend", async () => {
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);

    await act(async () => {
      root.render(
        <DashboardFrame
          api={apiClientMock}
          target={{ connectionId: "backend-a", contextId: "context-1", inferenceId: "run-1" }}
          dashboardId="job:job-1:remote"
          pluginName="example"
          contentRevision={7}
          src="/bridge/v1/jobs/token/job-1/plugins/example/dashboard/index.html"
          title="Remote"
          bridge={null}
          unavailable={null}
        />,
      );
    });

    expect(container.querySelector("iframe")?.getAttribute("src")).toBe(
      "http://main.example:8000/bridge/v1/jobs/token/job-1/plugins/example/dashboard/index.html?_perdura_rev=7",
    );

    await act(async () => {
      root.unmount();
    });
  });

  it("uses iframe src.origin for bridge postMessage traffic", async () => {
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);

    await act(async () => {
      root.render(
        <DashboardFrame
          api={apiClientMock}
          target={{ connectionId: "backend-a", contextId: "context-1", inferenceId: "run-1" }}
          dashboardId="job:job-1:overview"
          pluginName="job_calculator"
          contentRevision={1}
          src="http://ui.example:41234/bridge/v1/jobs/tok-1/job-1/plugins/job_calculator/dashboard/index.html"
          title="Overview"
          bridge={{
            bridge_version: "perdura.dashboard.bridge.v1",
            context_port: "perdura.context.get",
            token: "tok-1",
            ports: ["job_calculator.ui_event"],
          }}
          unavailable={null}
        />,
      );
    });

    const iframe = container.querySelector("iframe") as HTMLIFrameElement | null;
    expect(iframe).not.toBeNull();
    const postedMessages: Array<{ payload: unknown; targetOrigin: string }> = [];
    const contentWindow = iframe?.contentWindow;
    if (contentWindow === null || contentWindow === undefined) {
      throw new Error("DashboardFrame test requires an iframe contentWindow");
    }
    vi.spyOn(contentWindow, "postMessage").mockImplementation(
      (payload: unknown, targetOrigin: string | WindowPostMessageOptions | undefined) => {
        if (typeof targetOrigin === "string") {
          postedMessages.push({ payload, targetOrigin });
        }
      },
    );

    await act(async () => {
      iframe?.dispatchEvent(new Event("load"));
    });

    expect(iframe?.getAttribute("src")).toBe(
      "http://ui.example:41234/bridge/v1/jobs/tok-1/job-1/plugins/job_calculator/dashboard/index.html?_perdura_rev=1",
    );
    expect(postedMessages[0]?.targetOrigin).toBe("http://ui.example:41234");
    expect(postedMessages[0]?.payload).not.toHaveProperty("token");

    const wrongOriginEvent = new MessageEvent("message", {
      data: { type: "perdura.context.get" },
      origin: "http://main.example:8000",
    });
    Object.defineProperty(wrongOriginEvent, "source", {
      configurable: true,
      value: contentWindow,
    });
    window.dispatchEvent(wrongOriginEvent);
    expect(postedMessages).toHaveLength(1);

    const correctOriginEvent = new MessageEvent("message", {
      data: { type: "perdura.context.get" },
      origin: "http://ui.example:41234",
    });
    Object.defineProperty(correctOriginEvent, "source", {
      configurable: true,
      value: contentWindow,
    });
    window.dispatchEvent(correctOriginEvent);

    expect(postedMessages).toHaveLength(2);
    expect(postedMessages[1]?.targetOrigin).toBe("http://ui.example:41234");
    expect(postedMessages[1]?.payload).toEqual({
      type: "perdura.context.value",
      bridge_version: "perdura.dashboard.bridge.v1",
      context: { context_id: "context-1", inference_id: "run-1", ui_id: "job:job-1:overview", plugin_name: "job_calculator" },
    });

    await act(async () => {
      root.unmount();
    });
  });

  it("proxies granted iframe SDK calls through plugin-port endpoints", async () => {
    bridgeApiMock.bridgePortsCall.mockResolvedValue({ ok: true, value: 42 });
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);

    await act(async () => {
      root.render(
        <DashboardFrame
          api={apiClientMock}
          target={{ connectionId: "backend-a", contextId: "context-1", inferenceId: "run-1" }}
          dashboardId="job:job-1:open-ui"
          pluginName="job_calculator"
          contentRevision={1}
          src="http://ui.example:41234/bridge/v1/jobs/tok-1/job-1/plugins/job_calculator/dashboard/index.html"
          title="Open UI"
          bridge={{
            bridge_version: "perdura.dashboard.bridge.v1",
            context_port: "perdura.context.get",
            token: "tok-1",
            ports: ["calculator.compute"],
          }}
          unavailable={null}
        />,
      );
    });

    const iframe = container.querySelector("iframe") as HTMLIFrameElement | null;
    const postedMessages: Array<{ payload: unknown; targetOrigin: string }> = [];
    const contentWindow = iframe?.contentWindow;
    if (contentWindow === null || contentWindow === undefined) {
      throw new Error("DashboardFrame test requires an iframe contentWindow");
    }
    vi.spyOn(contentWindow, "postMessage").mockImplementation(
      (payload: unknown, targetOrigin: string | WindowPostMessageOptions | undefined) => {
        if (typeof targetOrigin === "string") {
          postedMessages.push({ payload, targetOrigin });
        }
      },
    );

    await act(async () => {
      iframe?.dispatchEvent(new Event("load"));
    });

    const apiCall = new MessageEvent("message", {
      data: {
        type: "perdura.port.call",
        id: "call-1",
        port: "calculator.compute",
        payload: { expression: "6*7" },
      },
      origin: "http://ui.example:41234",
    });
    Object.defineProperty(apiCall, "source", {
      configurable: true,
      value: contentWindow,
    });
    window.dispatchEvent(apiCall);

    await vi.waitFor(() => {
      expect(bridgeApiMock.bridgePortsCall).toHaveBeenCalledWith(
        "tok-1",
        "calculator.compute",
        { expression: "6*7" },
        undefined,
        apiClientMock.fetch,
      );
    }, untilObserved);
    await vi.waitFor(() => {
      expect(postedMessages.at(-1)).toEqual({
        payload: {
          type: "perdura.port.result",
          id: "call-1",
          ok: true,
          result: { ok: true, value: 42 },
          error: "",
        },
        targetOrigin: "http://ui.example:41234",
      });
    }, untilObserved);

    const ungrantedCall = new MessageEvent("message", {
      data: {
        type: "perdura.port.call",
        id: "call-2",
        port: "calculator.hidden",
        payload: {},
      },
      origin: "http://ui.example:41234",
    });
    Object.defineProperty(ungrantedCall, "source", {
      configurable: true,
      value: contentWindow,
    });
    window.dispatchEvent(ungrantedCall);

    await vi.waitFor(() => {
      expect(bridgeApiMock.bridgePortsCall).toHaveBeenCalledTimes(1);
    }, untilObserved);
    await vi.waitFor(() => {
      expect(postedMessages.at(-1)).toEqual({
        payload: {
          type: "perdura.port.result",
          id: "call-2",
          ok: false,
          error: "Plugin port is not granted: calculator.hidden",
        },
        targetOrigin: "http://ui.example:41234",
      });
    }, untilObserved);

    await act(async () => {
      root.unmount();
    });
  });

  it("handles a granted iframe SDK call before iframe load completes", async () => {
    bridgeApiMock.bridgePortsCall.mockResolvedValue({ result: 42 });
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);

    await act(async () => {
      root.render(
        <DashboardFrame
          api={apiClientMock}
          target={{ connectionId: "backend-a", contextId: "context-1", inferenceId: "run-1" }}
          dashboardId="job:job-1:open-ui"
          pluginName="job_calculator"
          contentRevision={1}
          src="http://ui.example:41234/bridge/v1/jobs/tok-1/job-1/plugins/job_calculator/dashboard/index.html"
          title="Open UI"
          bridge={{
            bridge_version: "perdura.dashboard.bridge.v1",
            context_port: "perdura.context.get",
            token: "tok-1",
            ports: ["calculator.compute"],
          }}
          unavailable={null}
        />,
      );
    });

    const iframe = container.querySelector("iframe") as HTMLIFrameElement | null;
    const contentWindow = iframe?.contentWindow;
    if (contentWindow === null || contentWindow === undefined) {
      throw new Error("DashboardFrame test requires an iframe contentWindow");
    }
    const postedMessages: Array<{ payload: unknown; targetOrigin: string }> = [];
    vi.spyOn(contentWindow, "postMessage").mockImplementation(
      (
        payload: unknown,
        targetOriginOrOptions: string | WindowPostMessageOptions | undefined,
      ) => {
        if (typeof targetOriginOrOptions !== "string") {
          return;
        }
        postedMessages.push({ payload, targetOrigin: targetOriginOrOptions });
      },
    );

    const earlyCall = new MessageEvent("message", {
      data: {
        type: "perdura.port.call",
        id: "early-call-1",
        port: "calculator.compute",
        payload: { expression: "1+1" },
      },
      origin: "http://ui.example:41234",
    });
    Object.defineProperty(earlyCall, "source", {
      configurable: true,
      value: contentWindow,
    });
    window.dispatchEvent(earlyCall);

    await vi.waitFor(() => {
      expect(bridgeApiMock.bridgePortsCall).toHaveBeenCalledWith(
        "tok-1",
        "calculator.compute",
        { expression: "1+1" },
        undefined,
        apiClientMock.fetch,
      );
    }, untilObserved);
    await vi.waitFor(() => {
      expect(postedMessages.at(-1)).toEqual({
        payload: {
          type: "perdura.port.result",
          id: "early-call-1",
          ok: true,
          result: { result: 42 },
          error: "",
        },
        targetOrigin: "http://ui.example:41234",
      });
    }, untilObserved);

    await act(async () => {
      root.unmount();
    });
  });

  it("remounts the iframe and refreshes the render URL when content revision changes", async () => {
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);

    await act(async () => {
      root.render(
        <DashboardFrame
          api={apiClientMock}
          target={{ connectionId: "backend-a", contextId: "context-1", inferenceId: "run-1" }}
          dashboardId="job:job-1:overview"
          pluginName="job_calculator"
          contentRevision={1}
          src="http://ui.example:41234/bridge/v1/jobs/tok-1/job-1/plugins/job_calculator/dashboard/index.html?mode=full"
          title="Overview"
          bridge={null}
          unavailable={null}
        />,
      );
    });

    const initialIframe = container.querySelector("iframe");
    expect(initialIframe?.getAttribute("src")).toBe(
      "http://ui.example:41234/bridge/v1/jobs/tok-1/job-1/plugins/job_calculator/dashboard/index.html?mode=full&_perdura_rev=1",
    );

    await act(async () => {
      root.render(
        <DashboardFrame
          api={apiClientMock}
          target={{ connectionId: "backend-a", contextId: "context-1", inferenceId: "run-1" }}
          dashboardId="job:job-1:overview"
          pluginName="job_calculator"
          contentRevision={2}
          src="http://ui.example:41234/bridge/v1/jobs/tok-1/job-1/plugins/job_calculator/dashboard/index.html?mode=full"
          title="Overview"
          bridge={null}
          unavailable={null}
        />,
      );
    });

    const revisedIframe = container.querySelector("iframe");
    expect(revisedIframe).not.toBe(initialIframe);
    expect(revisedIframe?.getAttribute("src")).toBe(
      "http://ui.example:41234/bridge/v1/jobs/tok-1/job-1/plugins/job_calculator/dashboard/index.html?mode=full&_perdura_rev=2",
    );

    await act(async () => {
      root.unmount();
    });
  });

  it("replaces the frame window when another owner uses the same application id and revision", async () => {
    const container = document.createElement("div"); document.body.append(container); const root = createRoot(container);
    const render = (contextId: string) => <DashboardFrame api={apiClientMock} target={{ connectionId: "backend-a", contextId, inferenceId: null }} dashboardId="reports" pluginName="reports" contentRevision={1} src={`/bridge/${contextId}/reports.html`} title="Report" bridge={null} unavailable={null} />;
    try {
      await act(async () => root.render(render("first-owner")));
      const first = container.querySelector("iframe");
      await act(async () => root.render(render("second-owner")));
      expect(container.querySelector("iframe")).not.toBe(first);
      expect(container.querySelector("iframe")?.src).toContain("/bridge/second-owner/reports.html");
    } finally { await act(async () => root.unmount()); }
  });
});
