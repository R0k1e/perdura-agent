import type { DashboardContextResultViewOutput, DashboardContextSummaryViewOutput, DashboardWorkActivityInteractionRequestOutput } from "@/generated/ui/schemas";
import { getLocale } from "@/infra/i18n/locale";
import { t } from "@/infra/i18n/t";
import { formatAbsoluteInstant } from "@/primitives/timeFormat";
import { activityLine, type ActivityLineParts } from "./activityLine";
import { recordRowParts, shortRecord, type RecordRow } from "./jobRecord";
import { formatSpanTotal } from "@/primitives/span";
import { formatTokens } from "./figures";

export type OutcomeKind = "delivered" | "needs_you" | "running" | "waiting" | "not_finished";

/** Outcomes the arriving ticket announces: the job reached its end for now, or needs the person. */
export const TICKET_OUTCOMES: ReadonlySet<OutcomeKind> = new Set(["delivered", "needs_you", "not_finished"]);

export type Outcome = Readonly<{ kind: OutcomeKind; why: string | null }>;

export function formatCost(cost: number): string {
  return new Intl.NumberFormat(getLocale(), { style: "currency", currency: "USD", minimumFractionDigits: 2, maximumFractionDigits: 2 }).format(cost);
}

type Cost = Pick<DashboardContextSummaryViewOutput, "cost" | "cost_basis" | "measured_cost" | "unmeasured_call_count">;

/**
 * The cost, or the known part of it with how many calls reported no usage. A
 * list row has no room for that note, so the `+` alone says it is a part.
 */
export function workCost(summary: Cost): Pick<Total, "value" | "secondLine"> {
  if (summary.cost == null) {
    const measured = summary.measured_cost;
    if (measured?.total_cost == null) return { value: t("personal.receipt.total.costUnknown") };
    const excluded = t("observability.usage.costWithoutUnmeasured", { count: summary.unmeasured_call_count ?? 0 });
    return {
      value: `${formatCost(measured.total_cost)}+`,
      secondLine: measured.includes_subscription ? `${t("personal.receipt.total.subscription")} ${excluded}` : excluded,
    };
  }
  return {
    value: formatCost(summary.cost),
    secondLine: summary.cost_basis === "subscription" ? t("personal.receipt.total.subscription") : undefined,
  };
}

export type Delivered = Readonly<{ key: string; title: string; detail: string; contextId: string; submissionId: string }>;

/** What one delivered result's file is: its extension, else its media type's subtype. */
function resultFormat(result: Pick<DashboardContextResultViewOutput, "resources" | "primary_resource_id">): string {
  const primary = result.resources.find(resource => resource.resource_id === result.primary_resource_id) ?? result.resources[0];
  if (primary === undefined) return "";
  const name = primary.name.split("/").at(-1) ?? primary.name;
  const extension = name.includes(".") ? name.split(".").at(-1) : undefined;
  return (extension ?? primary.media_type?.split("/").at(-1) ?? "").toUpperCase();
}

/**
 * `secondValue` is a peer figure on its own line; `secondLine` a quieter note on
 * the value; `usage` the model usage a cost was spent on, a quieter line below it.
 */
export type Total = Readonly<{ key: string; label: string; value: string; secondValue?: string; secondLine?: string; usage?: readonly string[] }>;

export const RECEIPT_RESULT_LIMIT = 5;
export const RECEIPT_WORK_ITEM_LINES = 4;

/** A row with its own moment: a fact, or a folded group of firings or waits. */
type ReceiptRow = Exclude<RecordRow, { kind: "code_runs" | "hidden" }>;

export type Receipt = Readonly<{
  workspace: string;
  workItem: string;
  pending: readonly DashboardWorkActivityInteractionRequestOutput[];
  record: readonly ReceiptRow[];
  fullRecord: readonly RecordRow[];
  stopCause: string | null;
  delivered: readonly Delivered[];
  totals: readonly Total[];
  outcome: Outcome;
}>;

/** File publications carry a series ID. Earlier completion results were versioned by WorkItem. */
function resultIdentity(contextId: string, versionId: string, seriesId: string | null | undefined, workItemId: string | null | undefined): string {
  return JSON.stringify([contextId, seriesId ?? workItemId ?? versionId]);
}

export function latestReceiptResults(results: readonly DashboardContextResultViewOutput[]): DashboardContextResultViewOutput[] {
  const latest = new Map<string, DashboardContextResultViewOutput>();
  for (const result of results) {
    const key = resultIdentity(result.context_id, result.result_id, result.series_id, result.work_item_id);
    const previous = latest.get(key);
    if (previous === undefined || result.version > previous.version || (result.version === previous.version && result.committed_at > previous.committed_at)) latest.set(key, result);
  }
  return [...latest.values()].sort((left, right) => left.committed_at - right.committed_at);
}

function latestResults(results: readonly DashboardContextResultViewOutput[]): Delivered[] {
  return latestReceiptResults(results).map(result => ({
    key: resultIdentity(result.context_id, result.result_id, result.series_id, result.work_item_id),
    title: result.title,
    detail: t("personal.receipt.format", { format: resultFormat(result), version: t("personal.resultVersion", { version: result.version }) }).replace(/^ · /, ""),
    contextId: result.context_id, submissionId: result.result_id,
  }));
}

/**
 * The collapsed record: what the person decided, what was delivered, the stop,
 * and every folded group. A record none of these name keeps its latest row, so
 * a collapsed record is never empty while the full one has rows.
 */
function receiptRecord(rows: readonly RecordRow[]): ReceiptRow[] {
  const visible: ReceiptRow[] = [];
  let previousVersion: string | null = null;
  for (const row of rows) {
    if (row.kind === "fired" && row.count > 1) {
      visible.push(row);
      previousVersion = null;
      continue;
    }
    if (row.kind !== "fact") continue;
    const { item } = row;
    if (item.kind === "result_submission") {
      const key = resultIdentity(item.context_id, item.detail.result_id, item.result?.series_id, item.work_item_id);
      const version = JSON.stringify([key, item.version]);
      if (version === previousVersion) continue;
      previousVersion = version;
    } else {
      if (!row.stop && item.kind !== "interaction_request" && item.kind !== "interaction_response") continue;
      if (item.kind === "interaction_response" && item.answered_by_policy === true) continue;
      previousVersion = null;
    }
    visible.push(row);
  }
  const latest = [...rows].reverse().find((row): row is ReceiptRow => row.kind !== "code_runs" && row.kind !== "hidden");
  return visible.length === 0 && latest !== undefined ? [latest] : visible;
}

/**
 * A job's or a workspace's four head figures. Its time is the time its Agents
 * spent executing, the figure its row lists, so a receipt and its row agree.
 */
export function workTotals(summary: DashboardContextSummaryViewOutput): Total[] {
  // Without a measured CodeRun there is nothing to count; say so rather than print zeros.
  const measured = summary.code_run_count > 0 || summary.active_seconds > 0 || summary.input_tokens > 0 || summary.output_tokens > 0;
  const notMeasured = t("personal.receipt.total.notMeasured");
  return [
    { key: "time", label: t("personal.receipt.total.activeTime"), value: formatSpanTotal(summary.active_seconds) },
    { key: "code_runs", label: t("personal.receipt.total.codeRuns"), value: measured ? String(summary.code_run_count) : notMeasured },
    { key: "usage", label: t("personal.receipt.total.usage"), ...(measured ? {
      value: t("personal.receipt.total.input", { count: formatTokens(summary.input_tokens) }),
      secondValue: t("personal.receipt.total.output", { count: formatTokens(summary.output_tokens) }) } : { value: notMeasured }) },
    { key: "cost", label: t("personal.receipt.total.cost"),
      ...workCost(summary) },
  ];
}

/**
 * A summary's Cost figure, a workspace's or a period's, stating the model usage
 * it was spent on, so no separate figure repeats the spend.
 */
export function summaryCost(summary: Cost & Pick<DashboardContextSummaryViewOutput, "input_tokens" | "output_tokens">): Pick<Total, "value" | "secondLine" | "usage"> {
  const measured = summary.input_tokens > 0 || summary.output_tokens > 0;
  return {
    ...workCost(summary),
    ...(measured ? { usage: [
      t("personal.receipt.total.input", { count: formatTokens(summary.input_tokens) }),
      t("personal.receipt.total.output", { count: formatTokens(summary.output_tokens) }),
    ] } : {}),
  };
}

/** A workspace's summary figures: its time, its CodeRuns and its cost with that cost's usage. */
export function summaryTotals(summary: DashboardContextSummaryViewOutput): Total[] {
  const measured = summary.code_run_count > 0 || summary.active_seconds > 0 || summary.input_tokens > 0 || summary.output_tokens > 0;
  return [
    { key: "time", label: t("personal.receipt.total.activeTime"), value: formatSpanTotal(summary.active_seconds) },
    { key: "code_runs", label: t("personal.receipt.total.codeRuns"), value: measured ? String(summary.code_run_count) : t("personal.receipt.total.notMeasured") },
    { key: "cost", label: t("personal.receipt.total.cost"), ...summaryCost(summary) },
  ];
}

/** The receipt of one job, as the record, the results and the job summary state it. */
export function buildReceipt({ workspace, workItem, summary, record, stopCause, results, outcome }: {
  workspace: string;
  workItem: string;
  summary: DashboardContextSummaryViewOutput;
  record: readonly RecordRow[];
  stopCause: string | null;
  results: readonly DashboardContextResultViewOutput[];
  outcome: Outcome;
}): Receipt {
  const facts = receiptRecord(record);
  const pending = facts.flatMap(row => row.kind === "fact" && row.item.kind === "interaction_request" && row.item.current_handling === "awaiting_response" ? [row.item] : []);
  return {
    workspace, workItem, pending, record: facts, fullRecord: shortRecord(record), stopCause, totals: workTotals(summary), outcome,
    delivered: latestResults(results),
  };
}

/** The printable content of the default receipt. */
export type ReceiptLine =
  | Readonly<{ kind: "title"; brand: string; title: string; stamp: string; tone: StampTone }>
  | Readonly<{ kind: "rule" }>
  | Readonly<{ kind: "label"; text: string }>
  | Readonly<{ kind: "work_item"; text: string }>
  | Readonly<{ kind: "row"; time: string; parts: ActivityLineParts; tone: "plain" | "stop" | "ask" }>
  | Readonly<{ kind: "item"; title: string; detail: string }>
  | Readonly<{ kind: "figures"; totals: readonly Total[] }>
  | Readonly<{ kind: "why"; text: string }>;

/**
 * A moment as the receipt prints it: the format every time inside its rows
 * uses, so the reader's locale states each one alike.
 */
export function receiptTime(at: number): string {
  return formatAbsoluteInstant(at);
}

export function outcomeLabel(kind: OutcomeKind): string {
  return t(`personal.receipt.outcomes.${kind}`);
}

type StampTone = "ok" | "ask" | "bad" | "plain";
const STAMP_TONE: Readonly<Record<OutcomeKind, StampTone>> = { delivered: "ok", needs_you: "ask", running: "plain", waiting: "plain", not_finished: "bad" };

export function stampTone(kind: OutcomeKind): StampTone { return STAMP_TONE[kind]; }

export function receiptTitle(receipt: Receipt): Extract<ReceiptLine, { kind: "title" }> {
  return { kind: "title", brand: t("personal.receipt.brand"), title: `${t("personal.receipt.name")} · ${receipt.workspace}`, stamp: receipt.pending.length === 0 ? outcomeLabel(receipt.outcome.kind)
    : t(receipt.pending.every(item => item.request_kind === "approval") ? "personal.receipt.awaitingApproval"
      : receipt.pending.every(item => item.request_kind !== "approval") ? "personal.receipt.awaitingAnswer" : "personal.receipt.outcomes.needs_you"), tone: stampTone(receipt.outcome.kind) };
}

export function receiptRowParts(row: RecordRow, receipt: Pick<Receipt, "stopCause">, compact = false): ActivityLineParts {
  const parts = recordRowParts(row, activityLine, receipt.stopCause);
  return compact && row.kind === "fact" && row.item.kind === "result_submission"
    ? { ...parts, meta: t("personal.receipt.recordVersion", { version: row.item.version }) }
    : parts;
}

export function receiptRowTone(row: RecordRow): "plain" | "stop" | "ask" {
  if (row.kind !== "fact") return "plain";
  if (row.stop) return "stop";
  return row.item.kind === "interaction_request" && row.item.current_handling === "awaiting_response" ? "ask" : "plain";
}

export function receiptLines(receipt: Receipt): ReceiptLine[] {
  const lines: ReceiptLine[] = [receiptTitle(receipt), { kind: "figures", totals: receipt.totals }];
  if (receipt.outcome.why !== null) lines.push({ kind: "why", text: receipt.outcome.why });
  lines.push({ kind: "rule" }, { kind: "label", text: t("personal.receipt.workItem") }, { kind: "work_item", text: receipt.workItem });
  if (receipt.fullRecord.length > 0) {
    lines.push({ kind: "rule" }, { kind: "label", text: t("personal.receipt.record") });
    for (const row of receipt.record) {
      lines.push({ kind: "row", time: receiptTime(row.at), parts: receiptRowParts(row, receipt, true), tone: receiptRowTone(row) });
    }
  }
  if (receipt.delivered.length > 0) {
    lines.push({ kind: "rule" }, { kind: "label", text: t("personal.receipt.delivered") });
    for (const item of receipt.delivered.slice(-RECEIPT_RESULT_LIMIT)) lines.push({ kind: "item", title: item.title, detail: item.detail });
  }
  return lines;
}

/** The words of a line of the record, as plain text. */
export function partsText({ lead, subject, after, meta }: ActivityLineParts): string {
  return `${lead}${subject === undefined ? "" : ` ${subject}`}${after ?? ""}${meta === undefined ? "" : ` · ${meta}`}`;
}

/** The receipt as plain text: exactly the lines it shows. */
export function receiptText(receipt: Receipt): string {
  const out: string[] = [];
  const rows = receiptLines(receipt);
  const timeWidth = Math.max(0, ...rows.map(line => line.kind === "row" ? line.time.length : 0));
  for (const line of rows) {
    switch (line.kind) {
      case "title": out.push(`${line.brand}  [ ${line.stamp} ]`, line.title); break;
      case "rule": if (out.at(-1) !== "") out.push(""); break;
      case "label": out.push(line.text); break;
      case "work_item": out.push(line.text); break;
      case "row": out.push(`${line.time.padEnd(timeWidth)}  ${partsText(line.parts)}`); break;
      case "item": out.push(`${line.title} (${line.detail})`); break;
      case "figures":
        for (const total of line.totals) {
          out.push(`${total.label}: ${total.value}`);
          if (total.secondValue !== undefined) out.push(total.secondValue);
          if (total.secondLine !== undefined) out.push(total.secondLine);
        }
        break;
      case "why": out.push(line.text); break;
    }
  }
  return out.join("\n").trim();
}
