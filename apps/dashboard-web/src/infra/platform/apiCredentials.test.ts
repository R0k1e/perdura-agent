import { createDashboardTestFetch } from "@/__tests__/dashboardTestFetch";
import { afterEach, describe, expect, it, vi } from "vitest";
import { createApiClient } from "./apiClient";
import { readApiCredential, setApiCredential } from "./apiCredentials";

afterEach(() => { setApiCredential("https://owner.example", null); vi.unstubAllGlobals(); });

describe("Instance API credentials", () => {
  it("uses the selected origin credential for REST and download requests", async () => {
    setApiCredential("https://owner.example", "owner-token");
    const fetch = vi.fn(async (_input: RequestInfo | URL, _init?: RequestInit) => new Response("bytes"));
    vi.stubGlobal("fetch", createDashboardTestFetch(fetch));
    const api = createApiClient("https://owner.example");
    await api.fetch("/ui-api/v1/files/content", { headers: { "X-Request-ID": "download" } });
    const headers = new Headers(fetch.mock.calls[0]?.[1]?.headers);
    expect(headers.get("Authorization")).toBe("Bearer owner-token");
    expect(headers.get("X-Request-ID")).toBe("download");
  });

  it("refuses to send an origin credential to a different origin", async () => {
    setApiCredential("https://owner.example", "owner-token");
    const fetch = vi.fn(async () => new Response());
    vi.stubGlobal("fetch", createDashboardTestFetch(fetch));
    await expect(createApiClient("https://owner.example").fetch(new URL("https://other.example/ui-api/v1/files"))).rejects.toThrow("origin");
    expect(fetch).toHaveBeenCalledTimes(0);
  });

  it("forgets rejected credentials while preserving a replacement submitted during the request", async () => {
    setApiCredential("https://owner.example", "old-token");
    let complete: (response: Response) => void = () => undefined;
    vi.stubGlobal("fetch", vi.fn(() => new Promise<Response>((resolve) => { complete = resolve; })));
    const pending = createApiClient("https://owner.example").fetch("/ui-api/v1/backend/section");
    setApiCredential("https://owner.example", "replacement-token");
    complete(new Response("{}", { status: 401 }));
    await expect(pending).rejects.toMatchObject({ status: 401 });
    expect(readApiCredential("https://owner.example")).toBe("replacement-token");
    vi.stubGlobal("fetch", vi.fn(async () => new Response("{}", { status: 401 })));
    await expect(createApiClient("https://owner.example").fetch("/ui-api/v1/backend/section")).rejects.toMatchObject({ status: 401 });
    expect(readApiCredential("https://owner.example")).toBe(null);
  });
});
