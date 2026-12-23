import { expect, it } from "vitest";
import { hasContextDetailOverlay, isContextPreviewFocus, readContextFocus } from "./contextTarget";
import { buildWorkspaceSearch, readWorkspaceUrlSnapshot } from "./workspaceUrlState";

it("retains a scoped history selection and an exact CodeRun return destination", () => {
  const target = { connectionId: "local", contextId: "research", inferenceId: null };
  const history = { filter: "work", range: "week", workItemId: "source-review", eventId: null };
  const focus = { kind: "history", ...history };
  expect(readContextFocus(JSON.stringify(focus), target)).toEqual(focus);
  expect(hasContextDetailOverlay(target, readContextFocus(JSON.stringify(focus), target))).toBe(false);
  const codeRun = { kind: "code_run", codeRunId: "opaque-recorded-code-run", returnTo: history };
  expect(readContextFocus(JSON.stringify(codeRun), { ...target, inferenceId: "recorded-run" })).toEqual(codeRun);
});

it("round-trips the global history filter independently of a selected work", () => {
  const focus = { kind: "history", filter: "decisions", range: "month", workItemId: null, eventId: null } as const;
  const search = `?center=history&item=${encodeURIComponent(JSON.stringify(focus))}`;
  const snapshot = readWorkspaceUrlSnapshot(search);
  expect(snapshot).toMatchObject({ center: "history", contextTarget: null, contextFocus: focus });
  expect(readWorkspaceUrlSnapshot(buildWorkspaceSearch(snapshot))).toEqual(snapshot);
});

it("a recorded CodeRun opens in the detail layer, with or without an Inference that submitted it", () => {
  const codeRun = { kind: "code_run", codeRunId: "opaque-recorded-code-run" } as const;
  expect(hasContextDetailOverlay({ connectionId: "local", contextId: "owner", inferenceId: "run" }, codeRun)).toBe(true);
  expect(hasContextDetailOverlay({ connectionId: "local", contextId: "owner", inferenceId: null }, codeRun)).toBe(true);
  expect(isContextPreviewFocus({ connectionId: "local", contextId: "owner", inferenceId: "run" }, codeRun)).toBe(true);
  expect(readContextFocus(JSON.stringify(codeRun), { connectionId: "local", contextId: "owner", inferenceId: "run" })).toEqual(codeRun);
});

it("canonicalizes legacy Run history keys in Activity and CodeRun return destinations", () => {
  const target = { connectionId: "local", contextId: "owner", inferenceId: "old-run" };
  const selection = { filter: "all", range: "week", workItemId: null, eventId: null, recordKey: "run:old-run" };
  const history = { kind: "history", ...selection };
  expect(readContextFocus(JSON.stringify(history), target)).toEqual({ ...history, recordKey: "inference:old-run" });
  const codeRun = { kind: "code_run", codeRunId: "recorded-code-run", returnTo: selection };
  expect(readContextFocus(JSON.stringify(codeRun), target)).toEqual({ ...codeRun, returnTo: { ...selection, recordKey: "inference:old-run" } });
});
