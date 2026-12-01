import { expect, it } from "vitest";
import { hasContextDetailOverlay, isContextPreviewFocus, readContextFocus } from "./contextTarget";
import { buildWorkspaceSearch, readWorkspaceUrlSnapshot } from "./workspaceUrlState";

it("retains a scoped history selection and an exact Step return destination", () => {
  const target = { connectionId: "local", contextId: "research", runId: null };
  const history = { filter: "work", range: "week", workItemId: "source-review", eventId: null };
  const focus = { kind: "history", ...history };
  expect(readContextFocus(JSON.stringify(focus), target)).toEqual(focus);
  expect(hasContextDetailOverlay(target, readContextFocus(JSON.stringify(focus), target))).toBe(false);
  const step = { kind: "step", stepId: "opaque-recorded-step", returnTo: history };
  expect(readContextFocus(JSON.stringify(step), { ...target, runId: "recorded-run" })).toEqual(step);
});

it("round-trips the global history filter independently of a selected work", () => {
  const focus = { kind: "history", filter: "decisions", range: "month", workItemId: null, eventId: null } as const;
  const search = `?center=history&item=${encodeURIComponent(JSON.stringify(focus))}`;
  const snapshot = readWorkspaceUrlSnapshot(search);
  expect(snapshot).toMatchObject({ center: "history", contextTarget: null, contextFocus: focus });
  expect(readWorkspaceUrlSnapshot(buildWorkspaceSearch(snapshot))).toEqual(snapshot);
});

it("a recorded Step opens in the detail layer only under its exact Run", () => {
  const step = { kind: "step", stepId: "opaque-recorded-step" } as const;
  expect(hasContextDetailOverlay({ connectionId: "local", contextId: "owner", runId: "run" }, step)).toBe(true);
  expect(hasContextDetailOverlay({ connectionId: "local", contextId: "owner", runId: null }, step)).toBe(false);
  expect(isContextPreviewFocus({ connectionId: "local", contextId: "owner", runId: "run" }, step)).toBe(true);
  expect(readContextFocus(JSON.stringify(step), { connectionId: "local", contextId: "owner", runId: "run" })).toEqual(step);
});
