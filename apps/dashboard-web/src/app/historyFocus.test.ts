import { expect, it } from "vitest";
import { hasContextDetailOverlay, isContextPreviewFocus, readContextFocus } from "./contextTarget";
import { buildWorkspaceSearch, readWorkspaceUrlSnapshot } from "./workspaceUrlState";

it("retains a scoped history selection and an exact CodeRun return destination", () => {
  const target = { connectionId: "local", contextId: "research", runId: null };
  const history = { filter: "work", range: "week", workItemId: "source-review", eventId: null };
  const focus = { kind: "history", ...history };
  expect(readContextFocus(JSON.stringify(focus), target)).toEqual(focus);
  expect(hasContextDetailOverlay(target, readContextFocus(JSON.stringify(focus), target))).toBe(false);
  const codeRun = { kind: "code_run", codeRunId: "opaque-recorded-code-run", returnTo: history };
  expect(readContextFocus(JSON.stringify(codeRun), { ...target, runId: "recorded-run" })).toEqual(codeRun);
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
  expect(hasContextDetailOverlay({ connectionId: "local", contextId: "owner", runId: "run" }, codeRun)).toBe(true);
  expect(hasContextDetailOverlay({ connectionId: "local", contextId: "owner", runId: null }, codeRun)).toBe(true);
  expect(isContextPreviewFocus({ connectionId: "local", contextId: "owner", runId: "run" }, codeRun)).toBe(true);
  expect(readContextFocus(JSON.stringify(codeRun), { connectionId: "local", contextId: "owner", runId: "run" })).toEqual(codeRun);
});
