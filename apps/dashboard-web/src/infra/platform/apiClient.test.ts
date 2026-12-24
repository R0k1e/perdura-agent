// @vitest-environment jsdom
import { createDashboardTestFetch } from "@/__tests__/dashboardTestFetch";

import { afterEach, describe, expect, it, vi } from "vitest";
import { createApiClient, createUnavailableApiClient, resolveBaseUrl } from "./apiClient";
import { ApiError } from "./apiError";

function problemResponse(status: number, statusText: string): Response {
  return new Response(
    JSON.stringify({
      detail: {
        code: "not_found",
        message: "Job job-123 was not found.",
        detail: { job_id: "job-123" },
        request_id: "req-42",
      },
    }),
    {
      headers: { "Content-Type": "application/json" },
      status,
      statusText,
    },
  );
}

describe("createApiClient", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("returns the response untouched when the request succeeds", async () => {
    const success = new Response("{}", {
      headers: { "Content-Type": "application/json" },
      status: 200,
    });
    vi.stubGlobal("fetch", createDashboardTestFetch(vi.fn(async () => success)));
    const client = createApiClient("http://backend.test");

    await expect(client.fetch("/ui-api/v1/jobs")).resolves.toBe(success);
  });

  it("rejects a problem response with structured data instead of a flattened string", async () => {
    vi.stubGlobal("fetch", createDashboardTestFetch(vi.fn(async () => problemResponse(404, "Not Found"))));
    const client = createApiClient("http://backend.test");

    const rejection = await client
      .fetch("/ui-api/v1/jobs/job-123")
      .then(() => null)
      .catch((error: unknown) => error);

    expect(rejection).toBeInstanceOf(ApiError);
    if (!(rejection instanceof ApiError)) {
      throw new Error("expected the transport to reject with an ApiError");
    }
    expect(rejection.status).toBe(404);
    expect(rejection.failure).toMatchObject({ kind: "problem", problem: { code: "not_found" } });
    expect(rejection.message).toBe("Job job-123 was not found.");
  });

  it("rejects an unparsable body with a distinguishable transport failure", async () => {
    vi.stubGlobal(
      "fetch",
      createDashboardTestFetch(vi.fn(
        async () =>
          new Response("upstream exploded", {
            status: 500,
            statusText: "Internal Server Error",
          }),
      )),
    );
    const client = createApiClient("http://backend.test");

    const rejection = await client
      .fetch("/ui-api/v1/jobs")
      .then(() => null)
      .catch((error: unknown) => error);

    if (!(rejection instanceof ApiError)) {
      throw new Error("expected the transport to reject with an ApiError");
    }
    expect(rejection.status).toBe(500);
    expect(rejection.failure.kind).toBe("unparsable");
    if (rejection.failure.kind !== "unparsable") {
      throw new Error("expected an unparsable transport failure");
    }
    expect(rejection.failure.body).toBe("upstream exploded");
  });

  it("prefixes relative paths with the resolved root", async () => {
    const fetchMock = vi.fn(async (_input: RequestInfo | URL, _init?: RequestInit) => new Response("{}", { status: 200 }));
    vi.stubGlobal("fetch", createDashboardTestFetch(fetchMock));
    const client = createApiClient("http://backend.test/");

    await client.fetch("ui-api/v1/jobs");

    expect(fetchMock.mock.calls[0]?.[0]).toBe("http://backend.test/ui-api/v1/jobs");
    expect(client.rootUrl()).toBe("http://backend.test");
  });

  it("keeps the mobile shell renderable before connection onboarding", async () => {
    const client = createUnavailableApiClient("mobile-app requires onboarding");

    expect(client.rootUrl()).toBe("");
    expect(() => client.url("/ui-api/v1/health")).toThrow(
      "mobile-app requires onboarding",
    );
    await expect(client.fetch("/ui-api/v1/health")).rejects.toThrow(
      "mobile-app requires onboarding",
    );
  });
});

describe("resolveBaseUrl for the desktop app", () => {
  afterEach(() => {
    delete window.__PERDURA_DESKTOP__;
  });

  it("uses the Runtime origin the desktop shell injected", () => {
    window.__PERDURA_DESKTOP__ = { runtimeOrigin: "http://127.0.0.1:8765/" };

    expect(resolveBaseUrl("desktop-app", "")).toBe("http://127.0.0.1:8765");
  });

  it("refuses to guess an origin when the shell provided none", () => {
    expect(() => resolveBaseUrl("desktop-app", "")).toThrow(
      /did not provide its Runtime origin/,
    );
  });

  it("keeps an explicitly configured remote connection", () => {
    window.__PERDURA_DESKTOP__ = { runtimeOrigin: "http://127.0.0.1:8765" };

    expect(
      resolveBaseUrl("desktop-app", "https://backend.example-tailnet.ts.net"),
    ).toBe("https://backend.example-tailnet.ts.net");
  });
});


describe("request cancellation", () => {
  it("keeps an aborted fetch as cancellation rather than a connection failure", async () => {
    const cancelled = new DOMException("The operation was aborted", "AbortError");
    vi.stubGlobal("fetch", createDashboardTestFetch(vi.fn().mockRejectedValue(cancelled)));
    await expect(createApiClient("https://host.example").fetch("/ui-api/v1/attention")).rejects.toBe(cancelled);
    vi.unstubAllGlobals();
  });
});
