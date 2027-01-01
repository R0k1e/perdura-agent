import { Grid, Row, Stack } from "@/primitives/StyleUtilities";
import { ConnectionError, DashboardContractError, type ConnectionFailure } from "./apiClient";
import { t } from "@/infra/i18n/t";
import type { TranslationKey } from "@/infra/i18n/t";
import { ApiError, planeSaturationDetail } from "@/infra/platform/apiError";
import type { ApiFailure, ApiProblemCode } from "@/infra/platform/apiError";
import { closedAgentRefusal, type ClosedAgentRefusal } from "@/infra/platform/agentOpenness";
import { ClosedAgentRecovery } from "@/infra/query/ClosedAgentRecovery";
import type { DashboardModelFailureViewOutput, DashboardCodeRunErrorViewOutput } from "@/generated/ui/schemas";
import { CodeBlock } from "@/primitives/CodeBlock";
import { DisclosurePanel } from "@/primitives/DisclosurePanel";
import { formatSpan } from "@/primitives/span";
import { z } from "zod";
import { Button } from "@/primitives/Button";
import { useCopyToClipboard } from "@/primitives/useCopyToClipboard";
import type { ReactNode } from "react";

const unavailableContextDetail = z.object({ context_id: z.string().min(1) });

export function failureScope(failure: unknown): string | null {
  if (failure instanceof ConnectionError) return `connection:${failure.rootUrl}`;
  if (!(failure instanceof ApiError) || failure.failure.kind !== "problem" || failure.failure.problem.code !== "unavailable") return null;
  const detail = unavailableContextDetail.safeParse(failure.failure.problem.detail);
  return detail.success ? `context:${detail.data.context_id}` : null;
}

/**
 * What a person is shown when a backend response failed. A decoded problem is
 * stated through the copy for its kind and keeps the backend's own sentence
 * beside it as evidence; a body the contract does not cover claims no kind at
 * all, because none was declared.
 */
export type BackendFailurePresentation =
  | {
      readonly kind: "problem";
      readonly statement: string;
      readonly originText: string;
      readonly requestId: string;
    }
  | { readonly kind: "unparsable"; readonly statement: string };

function failureKindKey(code: ApiProblemCode): TranslationKey {
  return `failure.kind.${code}`;
}

/**
 * The Dashboard's single reading of a backend failure. The kind decides the
 * sentence; `problem.message` is carried through untranslated because it is the
 * backend's own evidence, and `request_id` is carried through because a failure
 * nobody can cite is a failure nobody can investigate.
 *
 * A Dashboard-side error never reaches here: it has no ApiFailure and no status,
 * and presenting it this way would claim the backend explained something it
 * never saw.
 */
export function presentApiFailure(
  failure: ApiFailure,
  status: number,
  aggregate = false,
): BackendFailurePresentation {
  if (failure.kind === "unparsable") {
    return { kind: "unparsable", statement: t("failure.unreadableResponse", { status }) };
  }
  return {
    kind: "problem",
    statement: t(failure.problem.code === "unavailable" && unavailableContextDetail.safeParse(failure.problem.detail).success ? aggregate ? "failure.sourceUnavailable" : "failure.contextUnavailable" : failureKindKey(failure.problem.code)),
    originText: failure.problem.message,
    requestId: failure.problem.request_id,
  };
}

function closedAgentStatement(refusal: ClosedAgentRefusal): string {
  if (refusal.reason === "ancestor_not_open") return t(refusal.lifecycle === "closing" ? "failure.parentAgentClosing" : "failure.parentAgentClosed");
  return t(refusal.lifecycle === "closing" ? "failure.agentClosing" : "failure.agentClosed");
}

function presentApiError(error: ApiError, aggregate: boolean): BackendFailurePresentation {
  const closed = closedAgentRefusal(error);
  if (closed !== null && error.failure.kind === "problem") {
    return { kind: "problem", statement: closedAgentStatement(closed), originText: error.failure.problem.message, requestId: error.failure.problem.request_id };
  }
  const saturation = planeSaturationDetail(error);
  if (saturation === null || error.failure.kind !== "problem") {
    return presentApiFailure(error.failure, error.status, aggregate);
  }
  return {
    kind: "problem",
    statement: t("failure.planeSaturation", {
      budget: saturation.budget,
      limit: saturation.limit,
    }),
    originText: error.failure.problem.message,
    requestId: error.failure.problem.request_id,
  };
}

/**
 * The text a failure carries about itself. It supplies optional diagnostics for a
 * Dashboard-side failure, and the payload a Dashboard failure crosses a process
 * boundary as. It is never the statement of a backend problem, which is decided
 * by the problem's kind.
 */
export function failureDiagnosticText(failure: unknown): string {
  if (failure instanceof Error) {
    return failure.message;
  }
  return String(failure);
}

/**
 * A request that reached no response is stated by the kind the API client
 * classified, about the selected Perdura origin. Its cause is the engine's own
 * text and is never shown.
 */
function connectionStatement(error: ConnectionError): string {
  return error.failure.kind === "unreachable"
    ? t("failure.hostUnreachable", { origin: error.rootUrl })
    : t("failure.hostNoResponse", { origin: error.rootUrl, seconds: error.failure.budgetSeconds });
}

function connectionKindText(failure: ConnectionFailure): string {
  return failure.kind === "unreachable"
    ? t("failure.connectionKind.unreachable")
    : t("failure.connectionKind.noResponse", { seconds: failure.budgetSeconds });
}

export function failureStatement(failure: unknown, aggregate = false): string {
  if (failure instanceof DashboardContractError) return t("failure.dashboardContractMismatch");
  const presentation = failure instanceof ApiError ? presentApiError(failure, aggregate) : null;
  const unexpected = presentation === null && !(failure instanceof ConnectionError) && typeof failure !== "string" && !(failure instanceof DashboardContractError);
  return presentation?.statement ?? (failure instanceof ConnectionError ? connectionStatement(failure) : unexpected ? t("failure.unexpected") : failureDiagnosticText(failure));
}

function failureRequestId(failure: ApiError): string | null {
  const presentation = presentApiError(failure, false);
  return presentation.kind === "problem" ? presentation.requestId : failure.transport?.requestId ?? null;
}

function RequestIdLine({ requestId }: { requestId: string }) {
  const { copied, copy } = useCopyToClipboard();
  return <Row as="p" align="baseline" gap="tight" wrap="wrap" className="failure-note__request"><span>{t("failure.requestIdLabel")}: </span><code className="failure-note__request-id">{requestId}</code>{" "}<Button variant="ghost" size="sm" onClick={() => copy(requestId)}>{t(copied ? "failure.requestIdCopied" : "failure.copyRequestId")}</Button></Row>;
}

/**
 * The one citation a failure stated by its typed facts keeps: its request id,
 * without the backend's own sentence or its transport status.
 */
export function FailureRequestId({ failure }: { failure: unknown }) {
  const requestId = failure instanceof ApiError ? failureRequestId(failure) : null;
  return requestId === null ? null : <RequestIdLine requestId={requestId} />;
}

/** The same exact evidence is used by individual failures and grouped report coverage. */
export function FailureEvidence({ failure }: { failure: unknown }) {
  const presentation = failure instanceof ApiError ? presentApiError(failure, false) : null;
  const requestId = failure instanceof ApiError ? failureRequestId(failure) : null;
  if (failure instanceof ApiError) return <>
    {presentation?.kind === "problem" ? <Row as="p" align="baseline" gap="tight" wrap="wrap" className="failure-note__origin"><span>{t("failure.originLabel")}</span><code className="failure-note__origin-text">{presentation.originText}</code></Row> : null}
    {failure.transport !== null ? <>
      <code className="failure-note__origin-text">{failure.transport.method} {failure.transport.url}</code>
      <p>{t("failure.httpStatus", { status: failure.status })}</p>
      {failure.transport.contentType === null ? null : <p>{t("failure.contentTypeLabel")} <code className="failure-note__origin-text">{failure.transport.contentType}</code></p>}
      {failure.transport.allow === null ? null : <p>{t("failure.allowedMethodsLabel")} <code className="failure-note__origin-text">{failure.transport.allow}</code></p>}
    </> : null}
    {requestId === null ? null : <RequestIdLine requestId={requestId} />}
  </>;
  if (failure instanceof ConnectionError) return <><code className="failure-note__origin-text">{failure.endpoint}</code><Row as="p" align="baseline" gap="tight" wrap="wrap" className="failure-note__origin">{connectionKindText(failure.failure)}</Row></>;
  return <CodeBlock code={failureDiagnosticText(failure)} />;
}

export function FailureNote({ className, context, aggregate = false, failure, children }: { className?: string; context?: string; aggregate?: boolean; failure: unknown; children?: ReactNode }) {
  if (failure === null || failure === undefined) return null;
  const closed = closedAgentRefusal(failure);
  const hasEvidence = failure instanceof ApiError ? failure.failure.kind === "problem" || failure.transport !== null : typeof failure !== "string" && !(failure instanceof DashboardContractError);
  return <Grid columns="implicit" gap="tight" className={className === undefined ? "failure-note" : `failure-note ${className}`} role="alert">
    {context === undefined ? null : <p className="failure-note__context">{context}</p>}
    <p className="failure-note__statement">{failureStatement(failure, aggregate)}</p>
    {failureScope(failure)?.startsWith("context:") ? <p className="failure-note__context">{t(aggregate ? "failure.sourceRecovery" : "failure.contextRecovery")}</p> : null}
    {failure instanceof ConnectionError ? <p className="failure-note__context">{t("failure.connectionRecovery")}</p> : null}
    {closed === null ? null : <ClosedAgentRecovery refusal={closed} />}
    {children}
    {hasEvidence ? <DisclosurePanel className="failure-note__details" summary={t(failure instanceof ConnectionError ? "failure.connectionDetails" : "failure.diagnosticDetails")}><FailureEvidence failure={failure} /></DisclosurePanel> : null}
  </Grid>;
}

export function FailureDetails({ evidence }: { evidence: string }) {
  return <DisclosurePanel className="failure-note__details" summary={t("failure.diagnosticDetails")}><CodeBlock code={evidence} /></DisclosurePanel>;
}

/**
 * Why a model request failed, in the reader's language: the sentence its
 * provider code chooses, and the retries when they were exhausted. Never the
 * recorded class sentence and never the provider's text, which is detail.
 */
export function modelFailureReason(failure: Pick<DashboardModelFailureViewOutput, "code" | "attempts">): string {
  const reason = t(`failure.modelRequest.${failure.code}`);
  return failure.attempts == null ? reason : `${reason} ${t("failure.modelRequestAttempts", { attempts: failure.attempts })}`;
}

/**
 * A failed model request's technical details, one labelled fact per line: the
 * error code and category, the HTTP status, the exception its adapter stated,
 * the reply shape it rejected, how long the request ran, which streamed wait
 * timed out and its limit, how many model calls
 * it made, and what the provider said and, for a connection test, the address it called. Facts the record does not carry are left out.
 */
export function modelFailureEvidence(failure: DashboardModelFailureViewOutput): string {
  const lines: [TranslationKey, string | null | undefined][] = [
    ["failure.modelFailureDetail.error", failure.category == null ? failure.code : `${failure.code} (${failure.category})`],
    ["failure.modelFailureDetail.status", failure.status == null ? null : String(failure.status)],
    ["failure.modelFailureDetail.cause", [failure.cause_type, failure.cause].filter(part => part != null && part !== "").join(": ") || null],
    ["failure.modelFailureDetail.shape", failure.response_shape],
    ["failure.modelFailureDetail.elapsed", failure.elapsed_ms == null ? null : formatSpan(failure.elapsed_ms / 1000)],
    ["failure.modelFailureDetail.timeoutWait", failure.timeout_wait == null || failure.timeout_seconds == null ? null : t(`failure.modelFailureDetail.timeoutWaitValue.${failure.timeout_wait}`, { limit: formatSpan(failure.timeout_seconds) })],
    ["failure.modelFailureDetail.calls", failure.calls == null ? null : String(failure.calls)],
    ["failure.providerSaidLabel", failure.upstream],
    ["failure.modelFailureDetail.url", failure.request_url],
  ];
  return lines.filter((line): line is [TranslationKey, string] => line[1] != null && line[1] !== "").map(([label, value]) => t("failure.modelFailureDetail.line", { label: t(label), value })).join("\n");
}

/** A failed model request's technical details, collapsed under the reason that states it. */
export function ModelFailureDetails({ failure }: { failure: DashboardModelFailureViewOutput }) {
  return <FailureDetails evidence={modelFailureEvidence(failure)} />;
}

/** A failed model request's reason, with what the provider said beside it. */
export function ModelFailureStatement({ failure }: { failure: DashboardModelFailureViewOutput }) {
  return <Stack as="span" gap="tight" className="model-failure">
    <span className="model-failure__reason">{modelFailureReason(failure)}</span>
    {failure.upstream == null ? null : <span className="model-failure__upstream"><span className="model-failure__upstream-label">{t("failure.providerSaidLabel")}</span>{" "}<code className="failure-note__origin-text">{failure.upstream}</code></span>}
  </Stack>;
}

/** The typed facts a diagnostic keeps of a CodeRun's failure. */
export type CodeRunFailureFacts = Readonly<{
  category?: DashboardCodeRunErrorViewOutput["category"] | null;
  failure_code?: string | null;
  model_failure?: Pick<DashboardModelFailureViewOutput, "code" | "attempts"> | null;
}>;

/** A CodeRun's recorded cause, localized independently of its Agent-authored note. */
export function codeRunFailureReason(error: CodeRunFailureFacts | DashboardCodeRunErrorViewOutput | null | undefined): string {
  if (error?.model_failure != null) return modelFailureReason(error.model_failure);
  if (error?.failure_code === "browser_session_crashed") return t("failure.codeRun.browserCrashed");
  switch (error?.category) {
    case "input_validation": return t("failure.codeRun.inputValidation");
    case "policy_denied": return t("failure.codeRun.policyDenied");
    case "execution_failed": return t("failure.codeRun.executionFailed");
    case "sandbox_failed": return t("failure.codeRun.sandboxFailed");
    case "resource_exhausted": return t("failure.codeRun.resourceExhausted");
    default: return error == null || !("exception_type" in error) || error.exception_type == null ? t("failure.codeRun.unknown") : t("failure.codeRun.raised", { type: error.exception_type });
  }
}
