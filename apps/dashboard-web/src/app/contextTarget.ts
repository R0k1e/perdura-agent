import { z } from "zod";
import { FilesystemRoot } from "@/generated/ui/schemas";

export type ContextTarget = Readonly<{
  connectionId: string;
  contextId: string;
  inferenceId: string | null;
}>;

// "conversation" names a conversation intent: it opens the chat column and is never a page body.
export type ContextPage = "progress" | "applications" | "conversation" | "files" | "triggers" | "settings" | "records";

const CONTEXT_PAGES: readonly ContextPage[] = ["progress", "applications", "conversation", "files", "triggers", "settings", "records"];

// A recorded-time window counted back from when the feed is opened.
export const HISTORY_RANGES = ["today", "week", "month", "all"] as const;

const historySelectionShape = {
  filter: z.preprocess(value => value === "steps" ? "code_runs" : value, z.enum(["all", "work", "plan", "code_runs", "events", "results", "decisions", "replies", "inferences"])),
  range: z.enum(HISTORY_RANGES),
  // Inclusive local days; a workspace's Activity reads these instead of a named range.
  dates: z.object({ from: z.string().min(1), through: z.string().min(1) }).nullable().optional(),
  workItemId: z.string().min(1).nullable(),
  eventId: z.string().min(1).nullable(),
  global: z.boolean().optional(),
  workspace: z.literal(true).optional(),
  recordKey: z.string().min(1).optional(),
  presentation: z.literal("full").optional(),
};
const historySelectionSchema = z.object(historySelectionShape).refine((selection) => selection.workItemId === null || selection.eventId === null);

export type WorkHistorySelection = z.infer<typeof historySelectionSchema>;

const bindingSchema = z.object({ kind: z.enum(["variable", "handle"]), publicPath: z.string().min(1) });
export type NamespaceBinding = z.infer<typeof bindingSchema>;

const contextFocusSchema = z.discriminatedUnion("kind", [
  z.object({ kind: z.literal("history"), ...historySelectionShape }),
  z.object({ kind: z.literal("memory_index") }),
  z.object({ kind: z.literal("memory"), path: z.string().min(1) }),
  z.object({ kind: z.literal("event"), eventId: z.string().min(1), activityId: z.string().nullable() }),
  z.object({ kind: z.literal("inference") }),
  z.object({ kind: z.literal("code_run"), codeRunId: z.string().min(1), binding: bindingSchema.optional(), returnTo: historySelectionSchema.optional() }),
  z.object({ kind: z.literal("receipt"), workItemId: z.string().min(1) }),
  z.object({ kind: z.literal("submission"), submissionId: z.string().min(1) }),
  z.object({ kind: z.literal("resource"), resourceId: z.string().min(1) }),
  z.object({ kind: z.literal("work_item"), workItemId: z.string().min(1) }),
  z.object({ kind: z.literal("application"), applicationId: z.string().min(1) }),
  z.object({ kind: z.literal("channel"), channelId: z.string().min(1), preferLatest: z.literal(true).optional(), firstUnread: z.literal(true).optional() }),
  z.object({ kind: z.literal("message"), channelId: z.string().min(1), messageId: z.string().min(1), preferLatest: z.literal(true).optional() }),
  z.object({ kind: z.literal("thread"), channelId: z.string().min(1), messageId: z.string().min(1) }),
  z.object({ kind: z.literal("file"), root: FilesystemRoot, path: z.string().min(1) }),
  z.object({ kind: z.literal("directory"), root: FilesystemRoot, path: z.string() }),
]);

export type ContextFocus = z.infer<typeof contextFocusSchema>;

export type ContextPreview = Readonly<{ target: ContextTarget; focus: ContextFocus }>;
const contextPreviewSchema = z.object({ target: z.object({ connectionId: z.string().min(1), contextId: z.string().min(1), inferenceId: z.string().min(1).nullable().optional(), runId: z.string().min(1).nullable().optional() }).refine((target) => target.inferenceId !== undefined || target.runId !== undefined), focus: z.unknown() });

export function isContextPreviewFocus(target: ContextTarget | null, focus: ContextFocus | null): boolean {
  return target !== null && (hasContextDetailOverlay(target, focus) || focus?.kind === "application" || (focus?.kind === "inference" && target.inferenceId !== null));
}

export function readContextPreview(raw: string | null): ContextPreview | null {
  if (raw === null) return null;
  try {
    const parsed = contextPreviewSchema.safeParse(JSON.parse(raw));
    if (!parsed.success) return null;
    const target = { connectionId: parsed.data.target.connectionId, contextId: parsed.data.target.contextId, inferenceId: parsed.data.target.inferenceId !== undefined ? parsed.data.target.inferenceId : parsed.data.target.runId ?? null };
    const focus = readContextFocus(JSON.stringify(parsed.data.focus), target);
    return focus !== null && isContextPreviewFocus(target, focus) ? { target, focus } : null;
  } catch { return null; }
}

export function hasContextDetailOverlay(target: ContextTarget | null, focus: ContextFocus | null): boolean {
  if (target === null || focus === null) return false;
  switch (focus.kind) {
    case "memory": return target.inferenceId === null;
    case "receipt": return target.inferenceId === null;
    // Code of a subscription runs without an Inference.
    case "code_run":
    case "event":
    case "submission":
    case "resource":
    case "work_item": return true;
    default: return false;
  }
}

export function readContextFocus(raw: string | null, target: ContextTarget | null): ContextFocus | null {
  if (raw === null) return null;
  try {
    const value: unknown = JSON.parse(raw);
    let normalized = typeof value === "object" && value !== null && "kind" in value && value.kind === "run" ? { ...value, kind: "inference" } : value;
    if (typeof normalized === "object" && normalized !== null && "kind" in normalized && "stepId" in normalized) {
      if (normalized.kind === "step") {
        normalized = { ...normalized, kind: "code_run", codeRunId: normalized.stepId };
      } else if (normalized.kind === "variable" || normalized.kind === "handle") {
        normalized = { kind: "code_run", codeRunId: normalized.stepId, binding: normalized };
      }
    }
    if (typeof normalized === "object" && normalized !== null && "kind" in normalized && normalized.kind === "history" && "recordKey" in normalized && typeof normalized.recordKey === "string" && normalized.recordKey.startsWith("run:")) {
      normalized = { ...normalized, recordKey: `inference:${normalized.recordKey.slice(4)}` };
    }
    if (typeof normalized === "object" && normalized !== null && "kind" in normalized && normalized.kind === "code_run" && "returnTo" in normalized && typeof normalized.returnTo === "object" && normalized.returnTo !== null && "recordKey" in normalized.returnTo && typeof normalized.returnTo.recordKey === "string" && normalized.returnTo.recordKey.startsWith("run:")) {
      normalized = { ...normalized, returnTo: { ...normalized.returnTo, recordKey: `inference:${normalized.returnTo.recordKey.slice(4)}` } };
    }
    const parsed = contextFocusSchema.safeParse(normalized);
    if (target === null) return parsed.success && parsed.data.kind === "history" && parsed.data.workItemId === null && parsed.data.eventId === null ? parsed.data : null;
    if (!parsed.success || (parsed.data.kind === "history" && !historySelectionSchema.safeParse(parsed.data).success) || ((parsed.data.kind === "memory" || parsed.data.kind === "memory_index") && target.inferenceId !== null) || (parsed.data.kind === "inference" && target.inferenceId === null)) return null;
    return parsed.data;
  } catch { return null; }
}

export function normalizeContextPage(value: string | null): ContextPage {
  return CONTEXT_PAGES.find((page) => page === value) ?? "progress";
}

/** A rule's detail lives on Triggers. A firing's detail stays on Activity, where its row was read. */
export function canonicalContextPage(page: ContextPage, focus: ContextFocus | null): ContextPage {
  return page === "records" && focus?.kind === "event" && focus.activityId === null ? "triggers" : page;
}
