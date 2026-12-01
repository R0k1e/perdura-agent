import {
  PlaneSaturationDetail,
  RemoteProblemEnvelope,
  type PlaneSaturationDetailOutput,
  type RemoteProblemOutput,
} from "@/generated/ui/schemas";

export type ApiProblem = RemoteProblemOutput;

export type ApiProblemCode = ApiProblem["code"];

export type HttpFailureTransport = {
  readonly method: string;
  readonly url: string;
  readonly contentType: string | null;
  readonly allow: string | null;
  readonly requestId: string | null;
};

function diagnosticRequestUrl(input: string): string {
  const url = new URL(input);
  return `${url.origin}${url.pathname}`;
}

function diagnosticHeader(response: Response, name: string): string | null {
  const value = response.headers.get(name);
  return value === null ? null : value.slice(0, 512);
}

// A non-2xx response either explained itself with the application problem envelope
// the backend contract declares, or it returned something the contract does not
// cover. Conflating the two would leave callers guessing again, so the two cases
// stay separate members of one union.
export type ApiFailure =
  | { readonly kind: "problem"; readonly problem: ApiProblem }
  | { readonly kind: "unparsable"; readonly body: string };

export class ApiError extends Error {
  readonly status: number;
  readonly failure: ApiFailure;
  readonly retryAfterSeconds: number | null;
  readonly transport: HttpFailureTransport | null;

  constructor(
    status: number,
    failure: ApiFailure,
    retryAfterSeconds: number | null = null,
    transport: HttpFailureTransport | null = null,
  ) {
    super(
      failure.kind === "problem"
        ? failure.problem.message
        : `Request failed with status ${status}`,
    );
    this.name = "ApiError";
    this.status = status;
    this.failure = failure;
    this.retryAfterSeconds = retryAfterSeconds;
    this.transport = transport;
  }
}

function decodeJson(body: string): unknown {
  try {
    return JSON.parse(body) as unknown;
  } catch {
    return undefined;
  }
}

function decodeFailure(body: string): ApiFailure {
  const parsed = RemoteProblemEnvelope.safeParse(decodeJson(body));
  if (!parsed.success) {
    return { kind: "unparsable", body };
  }
  return { kind: "problem", problem: parsed.data.detail };
}

export async function apiErrorFromResponse(response: Response, request?: { method: string; url: string }): Promise<ApiError> {
  const body = await response.clone().text();
  const retryAfter = response.headers.get("Retry-After");
  const retryAfterSeconds = retryAfter === null ? null : Number.parseInt(retryAfter, 10);
  return new ApiError(
    response.status,
    decodeFailure(body),
    retryAfterSeconds !== null &&
      Number.isInteger(retryAfterSeconds) &&
      retryAfterSeconds >= 1
      ? retryAfterSeconds
      : null,
    request === undefined ? null : {
      method: request.method,
      url: diagnosticRequestUrl(request.url),
      contentType: diagnosticHeader(response, "Content-Type"),
      allow: diagnosticHeader(response, "Allow"),
      requestId: diagnosticHeader(response, "X-Request-ID"),
    },
  );
}

export function planeSaturationDetail(
  error: unknown,
): PlaneSaturationDetailOutput | null {
  if (!(error instanceof ApiError) || error.failure.kind !== "problem") {
    return null;
  }
  const parsed = PlaneSaturationDetail.safeParse(error.failure.problem.detail);
  return parsed.success ? parsed.data : null;
}

export function apiProblemCode(error: unknown): ApiProblemCode | null {
  if (!(error instanceof ApiError) || error.failure.kind !== "problem") {
    return null;
  }
  return error.failure.problem.code;
}
