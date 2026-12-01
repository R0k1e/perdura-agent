import { describe, expect, it } from "vitest";
import {
  ApiError,
  apiErrorFromResponse,
  apiProblemCode,
  planeSaturationDetail,
} from "./apiError";

function problemResponse(
  status: number,
  statusText: string,
  problem: Record<string, unknown>,
): Response {
  return new Response(JSON.stringify({ detail: problem }), {
    headers: { "Content-Type": "application/json" },
    status,
    statusText,
  });
}

const notFoundProblem = {
  code: "not_found",
  message: "Job job-123 was not found.",
  detail: { job_id: "job-123" },
  request_id: "req-42",
};

describe("apiErrorFromResponse", () => {
  it("decodes canonical request validation with safe field attribution", async () => {
    const detail = {
      refusal: "request_validation",
      issues: [{ location: ["body", "auth_mode"], category: "enum" }],
    };
    const error = await apiErrorFromResponse(problemResponse(400, "Bad Request", {
      code: "validation",
      message: "Request validation failed: body.auth_mode (enum).",
      detail,
      request_id: "safe-validation",
    }));
    expect(error.status).toBe(400);
    expect(error.failure).toEqual({
      kind: "problem",
      problem: {
        code: "validation",
        message: "Request validation failed: body.auth_mode (enum).",
        detail,
        request_id: "safe-validation",
      },
    });
  });

  it("decodes typed plane saturation and Retry-After without reading message prose", async () => {
    const response = problemResponse(503, "Unavailable", {
      code: "unavailable",
      message: "arbitrary transport prose",
      detail: {
        refusal: "plane_saturation",
        plane: "dashboard",
        budget: "stream",
        limit: 64,
      },
      request_id: "req-saturated",
    });
    response.headers.set("Retry-After", "2");
    const error = await apiErrorFromResponse(response);

    expect(planeSaturationDetail(error)).toMatchObject({ budget: "stream", limit: 64 });
    expect(error.retryAfterSeconds).toBe(2);
  });

  it("keeps application unavailable outside the saturation branch", async () => {
    const error = await apiErrorFromResponse(
      problemResponse(503, "Unavailable", {
        code: "unavailable",
        message: "job unavailable",
        detail: null,
        request_id: "req-job",
      }),
    );

    expect(planeSaturationDetail(error)).toBeNull();
    expect(error.retryAfterSeconds).toBeNull();
  });
  it("surfaces a problem envelope as structured data rather than a concatenated string", async () => {
    const error = await apiErrorFromResponse(
      problemResponse(404, "Not Found", notFoundProblem),
    );

    expect(error).toBeInstanceOf(ApiError);
    expect(error.status).toBe(404);
    expect(error.failure.kind).toBe("problem");
    if (error.failure.kind !== "problem") {
      throw new Error("expected a parsed problem failure");
    }
    expect(error.failure.problem.code).toBe("not_found");
    expect(error.failure.problem.message).toBe("Job job-123 was not found.");
    expect(error.failure.problem.detail).toEqual({ job_id: "job-123" });
    expect(error.failure.problem.request_id).toBe("req-42");
  });

  it("renders the problem message without the status line or the serialized envelope", async () => {
    const error = await apiErrorFromResponse(
      problemResponse(404, "Not Found", notFoundProblem),
    );

    expect(error.message).toBe("Job job-123 was not found.");
    expect(error.message).not.toContain("404");
    expect(error.message).not.toContain("{");
    expect(error.message).not.toContain("request_id");
  });

  it("distinguishes two problems that share one status by their code", async () => {
    const conflict = await apiErrorFromResponse(
      problemResponse(409, "Conflict", {
        code: "conflict",
        message: "Job job-123 is already running.",
        detail: null,
        request_id: "req-1",
      }),
    );
    const idempotencyConflict = await apiErrorFromResponse(
      problemResponse(409, "Conflict", {
        code: "idempotency_conflict",
        message: "Idempotency key was reused with a different payload.",
        detail: null,
        request_id: "req-2",
      }),
    );

    expect(conflict.status).toBe(idempotencyConflict.status);
    expect(apiProblemCode(conflict)).toBe("conflict");
    expect(apiProblemCode(idempotencyConflict)).toBe("idempotency_conflict");
  });

  it("keeps a non-JSON body as a distinguishable transport failure", async () => {
    const error = await apiErrorFromResponse(
      new Response("<html>Bad Gateway</html>", {
        headers: { "Content-Type": "text/html" },
        status: 502,
        statusText: "Bad Gateway",
      }),
    );

    expect(error.status).toBe(502);
    expect(error.failure.kind).toBe("unparsable");
    if (error.failure.kind !== "unparsable") {
      throw new Error("expected an unparsable transport failure");
    }
    expect(error.failure.body).toBe("<html>Bad Gateway</html>");
    expect(apiProblemCode(error)).toBeNull();
  });

  it("keeps JSON that is not a problem envelope as a transport failure rather than a problem", async () => {
    const error = await apiErrorFromResponse(
      new Response(JSON.stringify({ detail: "plain string detail" }), {
        headers: { "Content-Type": "application/json" },
        status: 422,
        statusText: "Unprocessable Entity",
      }),
    );

    expect(error.failure.kind).toBe("unparsable");
    if (error.failure.kind !== "unparsable") {
      throw new Error("expected an unparsable transport failure");
    }
    expect(error.failure.body).toBe('{"detail":"plain string detail"}');
    expect(apiProblemCode(error)).toBeNull();
  });

  it("keeps an empty body as a transport failure", async () => {
    const error = await apiErrorFromResponse(
      new Response(null, { status: 503, statusText: "Service Unavailable" }),
    );

    expect(error.status).toBe(503);
    expect(error.failure.kind).toBe("unparsable");
    if (error.failure.kind !== "unparsable") {
      throw new Error("expected an unparsable transport failure");
    }
    expect(error.failure.body).toBe("");
  });

  it("never renders a JSON fragment for an unparsable body", async () => {
    const error = await apiErrorFromResponse(
      new Response(JSON.stringify({ detail: { code: "unknown_code" } }), {
        headers: { "Content-Type": "application/json" },
        status: 500,
        statusText: "Internal Server Error",
      }),
    );

    expect(error.message).not.toContain("{");
    expect(error.message).toContain("500");
  });
});

describe("apiProblemCode", () => {
  it("returns null for anything that is not a parsed problem", () => {
    expect(apiProblemCode(new Error("404 Not Found"))).toBeNull();
    expect(apiProblemCode(null)).toBeNull();
    expect(apiProblemCode("not_found")).toBeNull();
    expect(apiProblemCode({ code: "not_found" })).toBeNull();
  });
});
