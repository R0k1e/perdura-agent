// @vitest-environment jsdom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { describe, expect, it, vi } from "vitest";
import { useConnectionApi } from "./useConnectionApi";

const clientFor = vi.hoisted(() => vi.fn((origin: string) => ({ origin })));
vi.mock("./providers", () => ({ useAppServices: () => ({ clientFor }) }));
vi.mock("./clientConnectionState", () => ({ useClientConnectionState: () => ({ activeConnection: { id: "local", label: "This computer", apiBaseUrl: "http://localhost" }, connectionBook: { entries: [{ id: "local", label: "This computer", apiBaseUrl: "http://localhost" }, { id: "remote", label: "Research server", apiBaseUrl: "https://host.example" }] } }) }));

describe("native connection resolution", () => {
  it("resolves the named connection without substituting the active connection", async () => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    const container = document.createElement("div");
    const root = createRoot(container);
    let selected: ReturnType<typeof useConnectionApi> | undefined;
    function Probe({ connectionId }: { connectionId: string | null }) { selected = useConnectionApi(connectionId); return null; }
    await act(async () => root.render(<Probe connectionId="remote" />));
    expect(selected?.connectionId).toBe("remote");
    expect(selected?.connectionLabel).toBe("Research server");
    expect(clientFor).toHaveBeenLastCalledWith("https://host.example");
    await act(async () => root.render(<Probe connectionId="missing" />));
    expect(selected?.api).toBeNull();
    expect(selected?.connectionId).toBeNull();
    expect(selected?.connectionLabel).toBeNull();
    await act(async () => root.render(<Probe connectionId={null} />));
    expect(selected?.connectionId).toBe("local");
    await act(async () => root.unmount());
  });
});
