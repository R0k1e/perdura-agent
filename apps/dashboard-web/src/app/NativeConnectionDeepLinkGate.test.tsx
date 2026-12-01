// @vitest-environment jsdom

import { untilObserved } from "@/__tests__/observedUpdate";
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { NativeConnectionDeepLinkGate } from "./NativeConnectionDeepLinkGate";

const { addRemoteConnection, getCurrent, onOpenUrl } = vi.hoisted(() => ({
  addRemoteConnection: vi.fn(),
  getCurrent: vi.fn(),
  onOpenUrl: vi.fn(),
}));

vi.mock("@tauri-apps/plugin-deep-link", () => ({
  getCurrent,
  onOpenUrl,
}));

vi.mock("./clientConnectionState", () => ({
  useClientConnectionState: () => ({ addRemoteConnection }),
}));

describe("NativeConnectionDeepLinkGate", () => {
  beforeEach(() => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    getCurrent.mockReset();
    onOpenUrl.mockReset();
    addRemoteConnection.mockReset();
    getCurrent.mockResolvedValue([
      "perdura://connect?origin=https%3A%2F%2Fbackend.example-tailnet.ts.net",
    ]);
    onOpenUrl.mockResolvedValue(() => undefined);
    addRemoteConnection.mockResolvedValue(undefined);
    vi.spyOn(window, "confirm").mockReturnValue(true);
  });

  afterEach(() => {
    vi.restoreAllMocks();
    document.body.innerHTML = "";
  });

  it("confirms and validates a startup link through the connection repository", async () => {
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);

    await act(async () => {
      root.render(
        <NativeConnectionDeepLinkGate mode="desktop-app">
          <div>app</div>
        </NativeConnectionDeepLinkGate>,
      );
    });
    await vi.waitFor(() => {
      expect(addRemoteConnection).toHaveBeenCalledWith(
        "https://backend.example-tailnet.ts.net",
      );
    }, untilObserved);

    expect(window.confirm).toHaveBeenCalledWith(
      expect.stringContaining("backend.example-tailnet.ts.net"),
    );
    expect(container.textContent).toContain("app");

    await act(async () => root.unmount());
  });

  it("does not validate a link that the user declines", async () => {
    vi.mocked(window.confirm).mockReturnValue(false);
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);

    await act(async () => {
      root.render(
        <NativeConnectionDeepLinkGate mode="desktop-app">
          <div>app</div>
        </NativeConnectionDeepLinkGate>,
      );
    });
    await vi.waitFor(() => expect(getCurrent).toHaveBeenCalled(), untilObserved);

    expect(addRemoteConnection).not.toHaveBeenCalled();

    await act(async () => root.unmount());
  });

  it("receives links during startup validation, deduplicates overlap and allows retries", async () => {
    const first = "perdura://connect?origin=https%3A%2F%2Ffirst.ts.net";
    const second = "perdura://connect?origin=https%3A%2F%2Fsecond.ts.net";
    let listener: ((links: string[]) => void) | undefined;
    let finish: (() => void) | undefined;
    onOpenUrl.mockImplementation(async (callback: (links: string[]) => void) => { listener = callback; return () => undefined; });
    getCurrent.mockResolvedValue([first]);
    addRemoteConnection.mockImplementationOnce(() => new Promise<void>((resolve) => { finish = resolve; }));
    const container = document.createElement("div"); document.body.append(container); const root = createRoot(container);
    try {
      await act(async () => root.render(<NativeConnectionDeepLinkGate mode="desktop-app">app</NativeConnectionDeepLinkGate>));
      expect(listener).toBeDefined();
      await act(async () => listener?.([first, second]));
      expect(addRemoteConnection.mock.calls.map(([origin]) => origin)).toEqual(["https://first.ts.net", "https://second.ts.net"]);
      await act(async () => finish?.());
      vi.mocked(window.confirm).mockReturnValueOnce(false);
      await act(async () => listener?.([first]));
      addRemoteConnection.mockRejectedValueOnce(new Error("Connection validation failed"));
      await act(async () => listener?.([first]));
      expect(container.textContent).toContain("Connection validation failed");
      await act(async () => listener?.([first]));
      expect(addRemoteConnection).toHaveBeenCalledTimes(4);
      expect(container.textContent).toBe("app");
    } finally { await act(async () => root.unmount()); }
  });
});
