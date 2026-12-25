import { queryIsContextOwned } from "./keys";

/**
 * The one table from an event's query family, as the server names it, to the kinds of
 * Context-owned read it can change. A read kind is the part of a cache key that says what
 * the read shows ("progress", "files", "directory"); `readKind` derives it from `keys.ts`.
 */
export const FAMILY_READS: Readonly<Record<string, readonly string[]>> = {
  contexts: ["directory", "personal", "personal-delegations", "receipt-period"],
  context_detail: ["detail", "state", "lifecycle", "events", "summary", "receipts"],
  inferences: ["inferences"],
  inference_detail: ["inference"],
  code_runs: ["receipt-period", "inference", "code-runs", "code-run", "channel-activity", "namespace", "summary", "receipts", "observability:usage", "observability:traces"],
  conversation: ["receipt-period", "conversation", "summary", "receipts", "channels", "channel-messages", "channel-activity", "channel-reply-thread", "history", "personal", "personal-delegations", "observability:message-history"],
  attention: ["attention"],
  results: ["receipt-period", "results", "workspace-results", "result", "resource", "receipts"],
  progress: ["receipt-period", "progress", "activity", "summary", "receipts", "personal-delegations"],
  applications: ["applications"],
  files: ["files"],
  settings: ["settings"],
  plugins: ["plugins", "plugin-configuration"],
  memory: ["memory"],
  // Host administration is announced on its own and never a Context read.
  backend: [],
};

const LISTED = new Set(Object.values(FAMILY_READS).flat());

/** What a Context-owned read shows, or `undefined` for a key this table cannot place. */
export function readKind(key: readonly unknown[]): string | undefined {
  if (key[0] === "contexts") {
    const kind = key[2] === "context" ? key[4] : key[2];
    return typeof kind === "string" ? kind : undefined;
  }
  if (key[0] === "observability") return typeof key[2] === "string" ? `observability:${key[2]}` : undefined;
  if (key[0] === "settings") return "settings";
  return undefined;
}

/** Whether every family named is one the table lists; an unlisted one makes its event unclassified. */
export function familiesAreClassified(families: readonly string[]): boolean {
  return families.length > 0 && families.every((family) => family in FAMILY_READS);
}

/**
 * The kinds of read these families can change; `null` means every Context read, which is
 * what an unclassified event refreshes.
 */
export function readsOfFamilies(families: readonly string[]): ReadonlySet<string> | null {
  if (!familiesAreClassified(families)) return null;
  return new Set(families.flatMap((family) => FAMILY_READS[family] ?? []));
}

/** A Context-owned read of a kind no family lists is refreshed on every change, so none is missed. */
export function readIsChangedBy(key: readonly unknown[], connectionId: string, reads: ReadonlySet<string> | null): boolean {
  if (!queryIsContextOwned(key, connectionId)) return false;
  if (reads === null) return true;
  const kind = readKind(key);
  return kind === undefined || !LISTED.has(kind) || reads.has(kind);
}
