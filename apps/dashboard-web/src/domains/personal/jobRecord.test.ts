import { describe, expect, it } from "vitest";
import type { ActivityItem } from "./activityLine";
import { activityLine } from "./activityLine";
import { jobRecord, recordRowParts, shortRecord, RECORD_ROWS } from "./jobRecord";

let seq = 0;
const fact = (kind: string, extra: Record<string, unknown> = {}) => ({ kind, context_id: "w", message_id: `m${++seq}`, source_seq: seq, recorded_at: 1000 + seq, ...extra }) as unknown as ActivityItem;
const step = (id: string) => fact("step", { run_id: "run", step_id: id });
const fired = (event: string) => fact("event_fired", { event_id: event, source_kind: "file", source: null, action_kind: "msg" });
const asked = () => fact("interaction_request", { title: "Q", permissions: [] });
const never = () => null;
const kinds = (items: ActivityItem[], stopped: () => string | null = never) => jobRecord(items, stopped).map(row => row.kind === "fact" ? `${row.item.kind}${row.stop ? ":stop" : ""}` : row.kind === "steps" || row.kind === "fired" ? `${row.kind}:${row.count}` : row.kind);

describe("the record of a job", () => {
  it("lists rows oldest first and folds the Steps between them into one count", () => {
    seq = 0;
    const items = [step("a"), step("b"), asked(), step("c"), fact("result_submission", { title: "R" })].reverse();
    expect(kinds(items)).toEqual(["interaction_request", "steps:1", "result_submission"]);
  });

  it("leaves out Steps after the last row", () => {
    seq = 0;
    expect(kinds([asked(), step("a"), step("b")])).toEqual(["interaction_request"]);
  });

  it("folds repeated firings of one subscription with nothing between them", () => {
    seq = 0;
    expect(kinds([fired("e"), fired("e"), fired("e"), fired("other"), fired("e")])).toEqual(["fired:3", "fired:1", "fired:1"]);
    seq = 0;
    expect(kinds([fired("e"), step("s"), fired("e")])).toEqual(["fired:1", "steps:1", "fired:1"]);
  });

  it("ends a group of firings at a wait on another subscription", () => {
    seq = 0;
    const waitOn = (event: string) => fact("work_change", { message_name: "work.wait.registered", work_item_ids: ["a"], goal: "g", wait: { registered_at: 900, subjects: [{ kind: "event", event_id: event, source_kind: "timer", source: null }] } });
    expect(kinds([fired("e"), waitOn("e"), fired("e"), waitOn("other"), fired("e")])).toEqual(["fired:2", "work_change", "fired:1"]);
  });

  it("leaves a recovered failed Step as an ordinary Step and keeps the one the execution stopped on", () => {
    seq = 0;
    const slip = [asked(), step("s1"), fact("step_outcome", { run_id: "run", step_id: "s1", terminal: { kind: "failed", error: null } }), step("s2"), asked()];
    expect(kinds(slip)).toEqual(["interaction_request", "steps:2", "interaction_request"]);
    seq = 0;
    const stop = [step("s1"), step("s2"), fact("step_outcome", { run_id: "run", step_id: "s2", terminal: { kind: "failed", error: null } })];
    expect(kinds(stop, () => "run")).toEqual(["step_outcome:stop"]);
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

  it("merges adjacent Step counts, including those on both sides of the hidden range", () => {
    seq = 0;
    const rows = jobRecord([asked(), step("first"), asked(), step("head"), ...Array.from({ length: 5 }, asked), step("tail"), ...Array.from({ length: 8 }, asked)], never);
    const short = shortRecord(rows);
    expect(short.filter(row => row.kind === "hidden")).toEqual([expect.objectContaining({ kind: "hidden", count: 5, steps: 2, item: expect.any(Object) })]);
    expect(short.map(row => row.kind).join()).not.toMatch(/(?:steps|hidden),(?:steps|hidden)/);

    const count = rows[1];
    expect(count?.kind).toBe("steps");
    if (count?.kind !== "steps") throw new Error("Expected a Step count");
    expect(shortRecord([rows[0]!, count, { ...count, key: "second", count: 2 }, rows[2]!])[1]).toEqual({ ...count, count: 3 });
  });

  it("reads a firing and the wait it resolved as one row, and an answer as the choice alone", () => {
    seq = 0;
    const firing = fired("e");
    const resolved = fact("work_change", { message_name: "work.wait.resolved", work_item_ids: ["a"], goal: "g", wait: { registered_at: 900, subjects: [{ kind: "event", event_id: "e", source_kind: "file", source: null }] } });
    const rows = jobRecord([firing, resolved], never);
    expect(rows.map(row => row.kind)).toEqual(["fired"]);
    expect(recordRowParts(rows[0]!, activityLine, null).meta).toBeDefined();
    seq = 0;
    const answer = fact("interaction_response", { request_title: "Skip?", request_permissions: [], summary: { intent: "choose_one", selected_label: "Skip", custom_text: "" } });
    const [row] = jobRecord([answer], never);
    expect(recordRowParts(row!, activityLine, null).meta).toBeUndefined();
    expect(recordRowParts(row!, activityLine, null).subject).toBe("Skip");
  });

  it("shows the latest rows with Step counts between them, never counted and never first", () => {
    seq = 0;
    const items = [step("a"), asked(), step("b"), asked(), step("c"), asked(), asked()];
    const rows = jobRecord(items, never);
    expect(rows.map(row => row.kind)).toEqual(["fact", "steps", "fact", "steps", "fact", "fact"]);
  });
});
