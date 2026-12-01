// @vitest-environment jsdom
import { untilObserved } from "@/__tests__/observedUpdate";
import { createDashboardTestFetch } from "@/__tests__/dashboardTestFetch";
import { act } from "react";
import { createRoot } from "react-dom/client";
import { expect, it, vi } from "vitest";
import { ChannelAttachment } from "./ChannelAttachment";
import { createApiClient } from "@/infra/platform/apiClient";
import { setApiCredential } from "@/infra/platform/apiCredentials";

it("opens image previews through authenticated blob requests", async () => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  vi.useFakeTimers();
  setApiCredential("https://attachment.example", "attachment-token");
  const api = createApiClient("https://attachment.example");
  let releaseBody: ((body: Blob) => void) | undefined;
  const bodyReady = new Promise<Blob>((resolve) => { releaseBody = resolve; });
  const fetch = vi.fn(async (_input: RequestInfo | URL, _init?: RequestInit) => {
    const response = new Response(null, { headers: { "Content-Type": "image/png" } });
    vi.spyOn(response, "blob").mockReturnValue(bodyReady);
    return response;
  });
  vi.stubGlobal("fetch", createDashboardTestFetch(fetch));
  const originalCreateObjectURL = URL.createObjectURL;
  const originalRevokeObjectURL = URL.revokeObjectURL;
  URL.createObjectURL = vi.fn(() => "blob:authenticated-image");
  URL.revokeObjectURL = vi.fn();
  const click = vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => undefined);
  const container = document.createElement("div"); document.body.append(container); const root = createRoot(container);
  try {
    await act(async () => root.render(<ChannelAttachment api={api} attachment={{ id: "resource", kind: "image", name: "evidence.png", meta: "image/png", url: "https://attachment.example/ui-api/v1/contexts/owner/resources/resource" }} />));
    expect(container.querySelector("img")).toBeNull();
    await act(async () => { releaseBody?.(new Blob(["image"], { type: "image/png" })); });
    expect(container.querySelector("img")?.src).toBe("blob:authenticated-image");
    await act(async () => container.querySelector("button")?.click());
    await act(async () => { await vi.waitFor(() => expect(document.querySelector('[role="dialog"] img')).not.toBeNull(), untilObserved); });
    expect(fetch).toHaveBeenCalledTimes(2);
    for (const call of fetch.mock.calls) expect(new Headers(call[1]?.headers).get("Authorization")).toBe("Bearer attachment-token");
    expect(document.querySelector('[role="dialog"] img')?.getAttribute("src")).toBe("blob:authenticated-image");
    await vi.runOnlyPendingTimersAsync();
  } finally {
    await act(async () => root.unmount());
    setApiCredential("https://attachment.example", null);
    URL.createObjectURL = originalCreateObjectURL; URL.revokeObjectURL = originalRevokeObjectURL; click.mockRestore(); vi.unstubAllGlobals(); vi.useRealTimers();
  }
});
