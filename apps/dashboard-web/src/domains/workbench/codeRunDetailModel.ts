import type { DashboardCodeRunStatus, DashboardCodeRunViewOutput } from "@/generated/ui/schemas";
import { codeRunNumber } from "@/infra/codeRunNumber";
import { t } from "@/infra/i18n/t";
import type { StatusTone } from "@/primitives/StatusDot";
import { codeRunTone, isFailedCodeRun } from "./format";

/** A bounded excerpt is not always whole JSON: it is read as its value when it is, and shown as recorded otherwise. */
export function parseRecordedJson(text: string): unknown {
  try {
    return JSON.parse(text) as unknown;
  } catch {
    return undefined;
  }
}

/** A settled CodeRun still waits while an Operation it raised has no outcome. */
export function codeRunIsWaiting(codeRun: Pick<DashboardCodeRunViewOutput, "status" | "operations">): boolean {
  return (codeRun.status === "queued" || codeRun.status === "succeeded")
    && codeRun.operations?.some((operation) => operation.outcome === null || operation.effects.some((effect) => effect.outcome === null));
}

export type CodeRunListFilter = "all" | "failed" | "waiting";

export type CodeRunListRow = Readonly<{
  codeRunId: string;
  number: number;
  label: string;
  searchText: string;
  status: DashboardCodeRunStatus;
  tone: StatusTone;
  tokens: number;
}>;

export function codeRunLabel(codeRun: Pick<DashboardCodeRunViewOutput, "title" | "number">): string {
  return codeRun.title ?? t("personal.codeRunNumber", { number: codeRunNumber(codeRun.number) });
}

/** The list's rows from the paged CodeRun records, so a long Context's list reads no detail. */
export function codeRunListRows(codeRuns: readonly DashboardCodeRunViewOutput[]): readonly CodeRunListRow[] {
  return codeRuns.map((codeRun) => ({
    codeRunId: codeRun.code_run_id,
    number: codeRunNumber(codeRun.number),
    label: codeRunLabel(codeRun),
    searchText: codeRun.title?.toLocaleLowerCase() ?? "",
    status: codeRun.status,
    tone: codeRunIsWaiting(codeRun) ? "wait" : codeRunTone(codeRun.status),
    tokens: (codeRun.usage?.input_tokens ?? 0) + (codeRun.usage?.output_tokens ?? 0),
  }));
}

/** Text search over the title, or an exact number; then the status filter. */
export function filterCodeRunRows(rows: readonly CodeRunListRow[], query: string, filter: CodeRunListFilter): readonly CodeRunListRow[] {
  const needle = query.trim().toLocaleLowerCase();
  const asNumber = /^\d+$/.test(needle) ? Number(needle) : null;
  return rows.filter((row) => {
    if (filter === "failed" && !isFailedCodeRun(row.status)) return false;
    if (filter === "waiting" && (row.tone !== "wait" || isFailedCodeRun(row.status))) return false;
    if (needle === "") return true;
    return row.number === asNumber || row.searchText.includes(needle);
  });
}
