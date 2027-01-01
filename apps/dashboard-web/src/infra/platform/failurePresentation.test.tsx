// @vitest-environment jsdom
import { createDashboardTestFetch } from "@/__tests__/dashboardTestFetch";

import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ApiError, type ApiProblemCode } from "@/infra/platform/apiError";
import { FailureNote, failureDiagnosticText, codeRunFailureReason } from "@/infra/platform/failurePresentation";
import { Locale, setLocale } from "@/infra/i18n/locale";
import { t } from "@/infra/i18n/t";
import { ConnectionError } from "@/infra/platform/apiClient";

function renderNote(node: React.ReactNode): { container: HTMLDivElement; unmount: () => void } {
  const container = document.createElement("div");
  document.body.appendChild(container);
  const root = createRoot(container);
  void act(() => {
    root.render(node);
  });
  return {
    container,
    unmount: () => {
      void act(() => root.unmount());
    },
  };
}

function backendProblem(
  code: ApiProblemCode,
  message: string,
  requestId: string,
): ApiError {
  return new ApiError(500, {
    kind: "problem",
    problem: { code, detail: null, message, request_id: requestId },
  });
}

beforeEach(() => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  setLocale(Locale.EN);
});

afterEach(() => {
  document.body.innerHTML = "";
  setLocale(Locale.EN);
});

describe("DFP-001 a decoded problem states its kind, quotes its origin and cites its request id", () => {
  it("renders the catalog sentence for the kind, never the backend's own sentence", () => {
    const { container, unmount } = renderNote(
      <FailureNote
        failure={backendProblem(
          "forbidden",
          "policy denied: subject=task:9 needs workspace.write",
          "req-7f31",
        )}
      />,
    );

    const statement = container.querySelector(".failure-note__statement")?.textContent;
    expect(statement).toBe("You are not allowed to do this.");
    expect(statement).not.toContain("policy denied");

    unmount();
  });

  it("renders the backend message verbatim as origin text", () => {
    const { container, unmount } = renderNote(
      <FailureNote
        failure={backendProblem(
          "conflict",
          "revision 41 lost to revision 42",
          "req-7f31",
        )}
      />,
    );

    const details = container.querySelector("details");
    expect(details?.open).toBe(false);
    expect(container.querySelectorAll("details")).toHaveLength(1);
    if (details === null) throw new Error("Expected backend diagnostics disclosure.");
    details.open = true;
    expect(details.querySelector("summary")?.textContent).toBe("Technical details");
    expect(details.querySelector(".failure-note__origin-text")?.textContent).toBe("revision 41 lost to revision 42");
    expect(details.querySelector(".failure-note__request-id")?.textContent).toBe("req-7f31");
    expect(container.querySelector(".failure-note__statement")?.closest("details")).toBeNull();

    unmount();
  });

  it("renders the request id as selectable document text, not as an attribute", () => {
    const { container, unmount } = renderNote(
      <FailureNote failure={backendProblem("internal", "boom", "req-7f31")} />,
    );

    const requestId = container.querySelector(".failure-note__request-id");
    expect(requestId?.textContent).toBe("req-7f31");
    expect(requestId?.getAttribute("aria-hidden")).toBeNull();
    expect(container.textContent).toContain("req-7f31");

    unmount();
  });

  it("copies the single canonical problem identity", async () => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, "clipboard", { configurable: true, value: { writeText } });
    const { container, unmount } = renderNote(<FailureNote failure={backendProblem("internal", "opaque", "req-copy")} />);
    await act(async () => container.querySelector<HTMLButtonElement>("button")?.click());
    expect(writeText).toHaveBeenCalledWith("req-copy");
    expect(container.querySelector("button")?.textContent).toBe("Copied");
    unmount();
  });

  it("groups exact problem and transport evidence in one closed disclosure", () => {
    const failure = new ApiError(409, {
      kind: "problem",
      problem: { code: "conflict", detail: null, message: "revision 41 lost to revision 42", request_id: "req-problem" },
    }, null, { method: "PATCH", url: "https://permissions.example/ui-api/v1/contexts/context-1/permissions", contentType: "application/json", allow: "GET, PATCH", requestId: "req-transport" });
    const { container, unmount } = renderNote(<FailureNote failure={failure} />);
    const details = container.querySelector("details");
    expect(container.querySelectorAll("details")).toHaveLength(1);
    expect(details?.open).toBe(false);
    if (details === null) throw new Error("Expected backend diagnostics disclosure.");
    details.open = true;
    expect([...details.querySelectorAll(".failure-note__origin-text")].map((node) => node.textContent)).toEqual(["revision 41 lost to revision 42", "PATCH https://permissions.example/ui-api/v1/contexts/context-1/permissions", "application/json", "GET, PATCH"]);
    expect([...details.querySelectorAll(".failure-note__request-id")].map((node) => node.textContent)).toEqual(["req-problem"]);
    expect(details.textContent).toContain("HTTP 409");
    expect(container.querySelector(".failure-note__statement")?.textContent).toBe("This changed before the request arrived, so the request no longer applies.");
    expect(container.querySelector(".failure-note__statement")?.closest("details")).toBeNull();
    unmount();
  });

  it("states the unavailable Context from typed detail without guessing from its message", () => {
    const failure = new ApiError(503, { kind: "problem", problem: { code: "unavailable", detail: { context_id: "owner" }, message: "Opaque owner failure", request_id: "req-owner" } });
    const { container, unmount } = renderNote(<FailureNote failure={failure} />);
    expect(container.querySelector(".failure-note__statement")?.textContent).toBe("This space is unavailable.");
    expect(container.querySelector("details")?.open).toBe(false);
    expect(container.querySelectorAll(".failure-note__request-id")).toHaveLength(1);
    unmount();
  });

  it("names every kind the wire contract can carry with its own sentence", () => {
    const sentences = new Set<string>();
    const wireKinds: readonly ApiProblemCode[] = [
      "validation",
      "unauthenticated",
      "forbidden",
      "not_found",
      "conflict",
      "idempotency_conflict",
      "rate_limited",
      "unavailable",
      "timeout",
      "internal",
    ];
    for (const code of wireKinds) {
      const { container, unmount } = renderNote(
        <FailureNote failure={backendProblem(code, "origin", "req-1")} />,
      );
      const statement = container.querySelector(".failure-note__statement")?.textContent ?? "";
      expect(statement.length, code).toBeGreaterThan(0);
      expect(statement, code).not.toBe("origin");
      sentences.add(statement);
      unmount();
    }
    expect(sentences.size).toBe(10);
  });
});

describe("DFP-003 an unreadable response claims no kind", () => {
  it("states that the reply could not be read and reports the status", () => {
    const { container, unmount } = renderNote(
      <FailureNote failure={new ApiError(502, { kind: "unparsable", body: "<html>bad gateway</html>" })} />,
    );

    const statement = container.querySelector(".failure-note__statement")?.textContent ?? "";
    expect(statement).toContain("502");
    expect(container.querySelector(".failure-note__request-id")).toBeNull();
    expect(container.querySelector(".failure-note__origin-text")).toBeNull();

    unmount();
  });

  it("does not borrow a kind sentence for a body the contract does not cover", () => {
    const { container, unmount } = renderNote(
      <FailureNote failure={new ApiError(500, { kind: "unparsable", body: "" })} />,
    );

    const statement = container.querySelector(".failure-note__statement")?.textContent ?? "";
    expect(statement).not.toBe("Something failed inside the backend while it handled this request.");

    unmount();
  });
});

describe("PSW-010 a saturation refusal has its own stated transient outcome", () => {
  it("renders typed saturation differently from ordinary unavailable", () => {
    const saturation = new ApiError(503, {
      kind: "problem",
      problem: {
        code: "unavailable",
        message: "arbitrary transport prose",
        detail: {
          refusal: "plane_saturation",
          plane: "dashboard",
          budget: "work",
          limit: 32,
        },
        request_id: "req-saturated",
      },
    });
    const first = renderNote(<FailureNote failure={saturation} />);
    const saturationStatement = first.container.querySelector(
      ".failure-note__statement",
    )?.textContent;
    expect(saturationStatement).toContain("work request limit (32)");
    expect(saturationStatement).not.toContain("arbitrary transport prose");
    first.unmount();

    const second = renderNote(
      <FailureNote
        failure={backendProblem("unavailable", "job unavailable", "req-job")}
      />,
    );
    expect(second.container.querySelector(".failure-note__statement")?.textContent).not.toBe(
      saturationStatement,
    );
    second.unmount();
  });
});

describe("DFP-004 a Dashboard-side failure is not dressed as a backend answer", () => {
  it("carries no request id and no origin label", () => {
    const { container, unmount } = renderNote(
      <FailureNote failure={new Error("resolveBaseUrl: mobile-app requires an onboarded origin.")} />,
    );

    expect(container.querySelector(".failure-note__request-id")).toBeNull();
    expect(container.querySelector(".failure-note__origin")).toBeNull();
    expect(container.textContent).toContain(
      "resolveBaseUrl: mobile-app requires an onboarded origin.",
    );

    unmount();
  });

  it("claims no problem kind for an error no backend explained", () => {
    const { container, unmount } = renderNote(
      <FailureNote failure={new Error("Backend connection is unavailable")} />,
    );

    const statement = container.querySelector(".failure-note__statement")?.textContent ?? "";
    expect(statement).not.toBe("The backend is not available right now. Try again once it is back.");
    expect(statement).toBe("This could not be completed. Try again. If it keeps happening, reload the page.");
    const diagnostics = container.querySelector("details");
    expect(diagnostics?.open).toBe(false);
    expect(diagnostics?.textContent).toContain("Backend connection is unavailable");

    unmount();
  });

  it.each([Locale.EN, Locale.ZH_CN])("keeps a rejected permissions response diagnostic behind a disclosure in %s", async (locale) => {
    setLocale(locale);
    const { vi } = await import("vitest");
    const { createApiClient } = await import("./apiClient");
    const { readContextPermissionsEndpointUiApiV1ContextsContextIdPermissionsGet } = await import("@/generated/ui/client");
    const fetch = vi.fn<typeof globalThis.fetch>().mockResolvedValue(new Response("{}", { status: 200, headers: { "Content-Type": "application/json" } }));
    vi.spyOn(globalThis, "fetch").mockImplementation(createDashboardTestFetch(fetch));
    try {
      const failure = await readContextPermissionsEndpointUiApiV1ContextsContextIdPermissionsGet("context-1", undefined, createApiClient("https://permissions.example").fetch).catch((error: unknown) => error);
      expect(failure).toBeInstanceOf(Error);
      const { container, unmount } = renderNote(<FailureNote failure={failure} />);
      const statement = container.querySelector(".failure-note__statement")?.textContent;
      const details = container.querySelector("details");
      expect(statement).toBe(locale === Locale.EN ? "This could not be completed. Try again. If it keeps happening, reload the page." : "未能完成此操作。请重试；如果问题持续，请重新加载页面。");
      expect(details?.open).toBe(false);
      expect(details?.querySelector("code")?.textContent).toBe(failureDiagnosticText(failure));
      expect(container.querySelector(".failure-note__request-id")).toBeNull();
      unmount();
    } finally { vi.restoreAllMocks(); }
  });

  it("renders a stated surface sentence without inventing backend structure", () => {
    const { container, unmount } = renderNote(
      <FailureNote failure="MCP server names must be unique" />,
    );

    expect(container.querySelector(".failure-note__statement")?.textContent).toBe(
      "MCP server names must be unique",
    );
    expect(container.querySelector(".failure-note__request-id")).toBeNull();

    unmount();
  });

  it("renders nothing at all when there is no failure", () => {
    const { container, unmount } = renderNote(<FailureNote failure={null} />);

    expect(container.textContent).toBe("");

    unmount();
  });
});


describe("connection rejection through the ApiClient public boundary", () => {
  it("renders method-refusal evidence without treating it as a validation problem", async () => {
    setLocale(Locale.EN);
    const { vi } = await import("vitest");
    const { createApiClient } = await import("./apiClient");
    const fetch = vi.fn<typeof globalThis.fetch>().mockResolvedValue(new Response("Method Not Allowed", { status: 405, headers: { Allow: "GET", "Content-Type": "text/plain", "X-Request-ID": "create-refused" } }));
    vi.spyOn(globalThis, "fetch").mockImplementation(createDashboardTestFetch(fetch));
    try {
      const failure = await createApiClient("https://selected.example").fetch("/ui-api/v1/contexts?token=secret", { method: "POST" }).catch((error: unknown) => error);
      const { container, unmount } = renderNote(<FailureNote failure={failure} />);
      expect(container.querySelector(".failure-note__statement")?.textContent).toContain("405");
      expect(container.querySelector("details")?.textContent).toBe("Technical detailsPOST https://selected.example/ui-api/v1/contextsHTTP 405Content-Type: text/plainAllow: GETRequest id: create-refused Copy request id");
      unmount();
    } finally { vi.restoreAllMocks(); }
  });
  it.each([Locale.EN, Locale.ZH_CN])("states a rejected fetch in %s by its kind and retains the actual endpoint as evidence", async (locale) => {
    setLocale(locale);
    const { vi } = await import("vitest");
    const { createApiClient } = await import("./apiClient");
    const fetch = vi.fn<typeof globalThis.fetch>().mockRejectedValue(new TypeError("Failed to fetch"));
    vi.spyOn(globalThis, "fetch").mockImplementation(createDashboardTestFetch(fetch));
    const failure = await createApiClient("https://host.example").fetch("/ui-api/v1/attention").catch((error: unknown) => error);
    const { container, unmount } = renderNote(<FailureNote failure={failure} />);
    expect(container.querySelector(".failure-note__statement")?.textContent).toBe(t("failure.hostUnreachable", { origin: "https://host.example" }));
    expect(container.querySelector("details")?.textContent).toBe(`${t("failure.connectionDetails")}https://host.example/ui-api/v1/attention${t("failure.connectionKind.unreachable")}`);
    unmount(); vi.restoreAllMocks();
  });
  it.each([Locale.EN, Locale.ZH_CN])("states a Host that did not answer in %s with its budget and never the engine's timeout text", (locale) => {
    setLocale(locale);
    const failure = new ConnectionError("https://host.example", "https://host.example/ui-api/v1/auth/session", { kind: "no-response", budgetSeconds: 30 }, new DOMException("signal timed out", "TimeoutError"));
    const { container, unmount } = renderNote(<FailureNote failure={failure} />);
    expect(container.querySelector(".failure-note__statement")?.textContent).toBe(t("failure.hostNoResponse", { origin: "https://host.example", seconds: 30 }));
    expect(container.querySelector("details")?.textContent).toBe(`${t("failure.connectionDetails")}https://host.example/ui-api/v1/auth/session${t("failure.connectionKind.noResponse", { seconds: 30 })}`);
    unmount();
  });
});


it("scopes an aggregate read refusal to its source while retaining the backend evidence", () => {
  const failure = new ApiError(503, { kind: "problem", problem: { code: "unavailable", detail: { context_id: "other-owner" }, message: "Opaque owner failure", request_id: "req-source" } });
  const { container, unmount } = renderNote(<FailureNote aggregate failure={failure} />);
  expect(container.querySelector(".failure-note__statement")?.textContent).toBe("A work source is unavailable.");
  expect([...container.querySelectorAll(".failure-note__context")].map(node => node.textContent)).toEqual(["Other sources may still be available. Retry to check this source again."]);
  expect(container.querySelector("details")?.open).toBe(false);
  expect(container.querySelector(".failure-note__request-id")?.textContent).toBe("req-source");
  unmount();
});

it.each([Locale.EN, Locale.ZH_CN])("states a browser crash as the cause of a CodeRun failed by its typed code in %s", (locale) => {
  setLocale(locale);
  try {
    const crashed = codeRunFailureReason({ category: "execution_failed", summary: "developer text", location: "agent_code:2", failure_code: "browser_session_crashed" });
    const generic = codeRunFailureReason({ category: "execution_failed", summary: "browser_session_crashed", location: "agent_code:2" });
    const otherCode = codeRunFailureReason({ category: "execution_failed", summary: "x", location: "agent_code:2", failure_code: "some_other_code" });

    expect(crashed).toBe(t("failure.codeRun.browserCrashed"));
    expect(generic).toBe(t("failure.codeRun.executionFailed"));
    expect(otherCode).toBe(generic);
    expect(crashed).not.toBe(generic);
  } finally {
    setLocale(Locale.EN);
  }
});

describe("a request that a closed Agent refused", () => {
  it.each([
    { reason: "context_not_open", lifecycle: "closed", statement: "failure.agentClosed" },
    { reason: "context_not_open", lifecycle: "closing", statement: "failure.agentClosing" },
    { reason: "ancestor_not_open", lifecycle: "closed", statement: "failure.parentAgentClosed" },
    { reason: "ancestor_not_open", lifecycle: "closing", statement: "failure.parentAgentClosing" },
  ] as const)("states $reason while $lifecycle instead of a missing permission", ({ reason, lifecycle, statement }) => {
    const failure = new ApiError(403, { kind: "problem", problem: { code: "forbidden", detail: { reason, context_id: "owner", lifecycle }, message: "refused", request_id: "req-1" } });
    const { container, unmount } = renderNote(<FailureNote failure={failure} />);
    expect(container.querySelector(".failure-note__statement")?.textContent).toBe(t(statement));
    unmount();
  });
});
