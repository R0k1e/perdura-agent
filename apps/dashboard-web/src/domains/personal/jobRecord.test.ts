import { describe, expect, it } from "vitest";
import type { ActivityItem } from "./activityLine";
import { activityLine } from "./activityLine";
import { jobRecord, recordRowParts, shortRecord, RECORD_ROWS } from "./jobRecord";

let seq = 0;
const fact = (kind: string, extra: Record<string, unknown> = {}) => ({ kind, context_id: "w", message_id: `m${++seq}`, source_seq: seq, recorded_at: 1000 + seq, ...extra }) as unknown as ActivityItem;
const codeRun = (id: string) => fact("code_run", { inference_id: "run", code_run_id: id });
const fired = (event: string) => fact("event_fired", { event_id: event, source_kind: "file", source: null, action_kind: "wake" });
const asked = () => fact("interaction_request", { title: "Q", permissions: [] });
const never = () => null;
const kinds = (items: ActivityItem[], stopped: () => string | null = never) => jobRecord(items, stopped).map(row => row.kind === "fact" ? `${row.item.kind}${row.stop ? ":stop" : ""}` : row.kind === "code_runs" || row.kind === "fired" ? `${row.kind}:${row.count}` : row.kind);

describe("the record of a job", () => {
  it("lists rows oldest first and folds the CodeRuns between them into one count", () => {
    seq = 0;
    const items = [codeRun("a"), codeRun("b"), asked(), codeRun("c"), fact("result_submission", { title: "R" })].reverse();
    expect(kinds(items)).toEqual(["interaction_request", "code_runs:1", "result_submission"]);
  });

  it("leaves out CodeRuns after the last row", () => {
    seq = 0;
    expect(kinds([asked(), codeRun("a"), codeRun("b")])).toEqual(["interaction_request"]);
  });

  it("folds repeated firings of one subscription with nothing between them", () => {
    seq = 0;
    expect(kinds([fired("e"), fired("e"), fired("e"), fired("other"), fired("e")])).toEqual(["fired:3", "fired:1", "fired:1"]);
    seq = 0;
    expect(kinds([fired("e"), codeRun("s"), fired("e")])).toEqual(["fired:1", "code_runs:1", "fired:1"]);
  });

  it("leaves a recovered failed CodeRun as an ordinary CodeRun and keeps the one the execution stopped on", () => {
    seq = 0;
    const slip = [asked(), codeRun("s1"), fact("code_run_outcome", { inference_id: "run", code_run_id: "s1", terminal: { status: "failed", error: null } }), codeRun("s2"), asked()];
    expect(kinds(slip)).toEqual(["interaction_request", "code_runs:2", "interaction_request"]);
    seq = 0;
    const stop = [codeRun("s1"), codeRun("s2"), fact("code_run_outcome", { inference_id: "run", code_run_id: "s2", terminal: { status: "failed", error: null } })];
    expect(kinds(stop, () => "run")).toEqual(["code_run_outcome:stop"]);
    expect(kinds(stop)).toEqual([]);
  });

  it("keeps a long record's first and last rows around one row that counts the rest", () => {
    seq = 0;
    const rows = jobRecord(Array.from({ length: 30 }, asked), never);
    const short = shortRecord(rows);
    expect(short).toHaveLength(RECORD_ROWS);
    expect(short[0]).toBe(rows[0]);
    expect(short.at(-1)).toBe(rows.at(-1));
    const hidden = short.find(row => row.kind === "hidden");
    expect(hidden?.kind === "hidden" ? hidden.count : 0).toBe(30 - (RECORD_ROWS - 1));
  });

  it("merges adjacent CodeRun counts, including those on both sides of the hidden range", () => {
    seq = 0;
    const rows = jobRecord([asked(), codeRun("first"), asked(), codeRun("head"), ...Array.from({ length: 5 }, asked), codeRun("tail"), ...Array.from({ length: 8 }, asked)], never);
    const short = shortRecord(rows);
    expect(short.filter(row => row.kind === "hidden")).toEqual([expect.objectContaining({ kind: "hidden", count: 5, codeRuns: 2, item: expect.any(Object) })]);
    expect(short.map(row => row.kind).join()).not.toMatch(/(?:code_runs|hidden),(?:code_runs|hidden)/);

    const count = rows[1];
    expect(count?.kind).toBe("code_runs");
    if (count?.kind !== "code_runs") throw new Error("Expected a CodeRun count");
    expect(shortRecord([rows[0]!, count, { ...count, key: "second", count: 2 }, rows[2]!])[1]).toEqual({ ...count, count: 3 });
  });

  it("reads an answer as the choice alone", () => {
    seq = 0;
    const answer = fact("interaction_response", { request_title: "Skip?", request_permissions: [], summary: { intent: "choose_one", selected_label: "Skip", custom_text: "" } });
    const [row] = jobRecord([answer], never);
    expect(recordRowParts(row!, activityLine, null).meta).toBeUndefined();
    expect(recordRowParts(row!, activityLine, null).subject).toBe("Skip");
  });

  it("shows the latest rows with CodeRun counts between them, never counted and never first", () => {
    seq = 0;
    const items = [codeRun("a"), asked(), codeRun("b"), asked(), codeRun("c"), asked(), asked()];
    const rows = jobRecord(items, never);
    expect(rows.map(row => row.kind)).toEqual(["fact", "code_runs", "fact", "code_runs", "fact", "fact"]);
  });

  it("folds endpoint firings using exact backend fire counts beyond 256", () => {
    seq = 0;
    const first = fact("event_fired", {
      message_id: "fire-1",
      recorded_at: 100,
      event_id: "sub-a",
      source_kind: "timer",
      source: { kind: "timer", interval_seconds: 1, max_fires: 300 },
      action_kind: "code",
      detail: { context_id: "owner", event_id: "sub-a" },
    });
    const run = fact("code_run", { inference_id: null, code_run_id: "r-1", recorded_at: 100.1, inference_wake_message_id: "fire-1" });
    const last = fact("event_fired", {
      message_id: "fire-300",
      recorded_at: 399,
      event_id: "sub-a",
      source_kind: "timer",
      source: { kind: "timer", interval_seconds: 1, max_fires: 300 },
      action_kind: "code",
      detail: { context_id: "owner", event_id: "sub-a" },
    });
    const rows = jobRecord([first, run, last], never, {}, { "fire-1": 299 });
    expect(rows).toHaveLength(1);
    const [only] = rows;
    expect(only?.kind).toBe("fired");
    if (only?.kind !== "fired") throw new Error("Expected folded fired row");
    expect(only.count).toBe(300);
    expect(only.last.recorded_at - only.at).toBe(299);
    const parts = recordRowParts(only, activityLine, null);
    expect(parts.after).toContain("300");
  });
});
