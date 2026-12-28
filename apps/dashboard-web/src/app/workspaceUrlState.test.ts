// @vitest-environment jsdom
import { describe, expect, it } from "vitest";
import { buildWorkspaceSearch, readWorkspaceHistoryState, readWorkspaceUrlSnapshot, writeWorkspaceUrl } from "./workspaceUrlState";

describe("product URL boundary", () => {
  it("opens a saved Step and preserves its history selection", () => {
    const item = { kind: "step", stepId: "s-old", returnTo: { filter: "steps", range: "week", workItemId: null, eventId: null } };
    const selected = readWorkspaceUrlSnapshot(`?center=work&connection=remote&context=owner&run=old&page=records&item=${encodeURIComponent(JSON.stringify(item))}`);
    expect(selected.contextFocus).toEqual({ kind: "code_run", codeRunId: "s-old", returnTo: { ...item.returnTo, filter: "code_runs" } });
    expect(readWorkspaceUrlSnapshot(buildWorkspaceSearch(selected))).toEqual(selected);
  });

  it.each(["variable", "handle"])("keeps the original settlement and path of a saved %s", (kind) => {
    const preview = { target: { connectionId: "remote", contextId: "owner", runId: "run-old" }, focus: { kind, stepId: "s-old", publicPath: "stock[2]" } };
    const selected = readWorkspaceUrlSnapshot(`?preview=${encodeURIComponent(JSON.stringify(preview))}`);
    expect(selected.preview?.focus).toEqual({ kind: "code_run", codeRunId: "s-old", binding: { kind, publicPath: "stock[2]" } });
    expect(readWorkspaceUrlSnapshot(buildWorkspaceSearch(selected))).toEqual(selected);
  });

  it("opens the Steps filter on the CodeRuns of the saved range", () => {
    const item = { kind: "history", filter: "steps", range: "month", workItemId: null, eventId: null };
    const selected = readWorkspaceUrlSnapshot(`?center=history&item=${encodeURIComponent(JSON.stringify(item))}`);
    expect(selected.contextFocus).toEqual({ ...item, filter: "code_runs" });
  });
  it("keeps preview ownership separate from a global or searched body and refuses body-page preview targets", () => {
    const preview = { target: { connectionId: "remote", contextId: "artifact-owner", inferenceId: null }, focus: { kind: "submission", submissionId: "report" } };
    const selection = readWorkspaceUrlSnapshot(`?center=results&search=1&q=report&preview=${encodeURIComponent(JSON.stringify(preview))}`);
    expect(selection).toMatchObject({ center: "receipts", contextTarget: null, preview, searchOpen: true, searchQuery: "report" });
    expect(readWorkspaceUrlSnapshot(buildWorkspaceSearch(selection))).toEqual(selection);
    for (const focus of [{ kind: "file", root: "workspace", path: "report.html" }, { kind: "unknown" }]) {
      expect(readWorkspaceUrlSnapshot(`?preview=${encodeURIComponent(JSON.stringify({ ...preview, focus }))}`).preview).toBeNull();
    }
    expect(readWorkspaceUrlSnapshot("?preview=malformed").preview).toBeNull();
  });
  it("round trips a run-owned CodeRun preview while retaining an ownerless Activity body", () => {
    const preview = { target: { connectionId: "remote", contextId: "owner", inferenceId: "recorded-run" }, focus: { kind: "code_run", codeRunId: "recorded-code-run" } };
    const selected = readWorkspaceUrlSnapshot(`?center=history&preview=${encodeURIComponent(JSON.stringify(preview))}`);
    expect(selected).toMatchObject({ center: "history", contextTarget: null, contextFocus: null, preview });
    expect(readWorkspaceUrlSnapshot(buildWorkspaceSearch(selected))).toEqual(selected);
  });
  it("canonicalizes a legacy preview's run owner and focus as an Inference", () => {
    const legacyPreview = { target: { connectionId: "remote", contextId: "owner", runId: "old-bookmark-run" }, focus: { kind: "run" } };
    const selected = readWorkspaceUrlSnapshot(`?center=work&preview=${encodeURIComponent(JSON.stringify(legacyPreview))}`);
    expect(selected.preview).toEqual({ target: { connectionId: "remote", contextId: "owner", inferenceId: "old-bookmark-run" }, focus: { kind: "inference" } });
    const canonical = decodeURIComponent(buildWorkspaceSearch(selected));
    expect(canonical).toContain('"inferenceId":"old-bookmark-run"');
    expect(canonical).toContain('"kind":"inference"');
    expect(canonical).not.toContain('"runId"');
    expect(canonical).not.toContain('"kind":"run"');
  });
  it("decodes a legacy run focus into the canonical Inference focus", () => {
    const legacyFocus = encodeURIComponent(JSON.stringify({ kind: "run" }));
    const selected = readWorkspaceUrlSnapshot(`?center=work&connection=remote&context=owner&inference=old-run&page=records&item=${legacyFocus}`);
    expect(selected).toMatchObject({ contextTarget: { inferenceId: "old-run" }, contextFocus: { kind: "inference" } });
    expect(decodeURIComponent(buildWorkspaceSearch(selected))).toContain('"kind":"inference"');
  });
  it("selects the catalog in unified Settings and keeps global Results ownerless", () => {
    const catalog = readWorkspaceUrlSnapshot("?center=settings&section=plugins&plugin=research");
    expect(catalog).toMatchObject({ center: "settings", settingsSection: "plugins", pluginTarget: "research", contextTarget: null });
    expect(buildWorkspaceSearch(catalog)).toBe("?center=settings&section=plugins&plugin=research");
    const results = readWorkspaceUrlSnapshot("?center=results&connection=remote&context=owner");
    expect(results).toMatchObject({ center: "receipts", contextTarget: null, pluginTarget: null });
    expect(readWorkspaceUrlSnapshot(buildWorkspaceSearch(results))).toEqual(results);
  });
  it("opens a rule's detail linked from Activity on Triggers, and keeps a firing on Activity", () => {
    const rule = readWorkspaceUrlSnapshot(`?center=work&connection=remote&context=owner&page=records&item=${encodeURIComponent(JSON.stringify({ kind: "event", eventId: "daily", activityId: null }))}`);
    expect(rule).toMatchObject({ contextPage: "triggers", contextFocus: { kind: "event", eventId: "daily", activityId: null } });
    const firing = readWorkspaceUrlSnapshot(`?center=work&connection=remote&context=owner&page=records&item=${encodeURIComponent(JSON.stringify({ kind: "event", eventId: "daily", activityId: "fired" }))}`);
    expect(firing.contextPage).toBe("records");
  });
  it("addresses the live Memory index without a synthetic concept path", () => {
    const focus = encodeURIComponent(JSON.stringify({ kind: "memory_index" }));
    const snapshot = readWorkspaceUrlSnapshot(`?center=work&connection=remote&context=owner&page=files&item=${focus}`);
    expect(snapshot.contextFocus).toEqual({ kind: "memory_index" });
    expect(readWorkspaceUrlSnapshot(buildWorkspaceSearch(snapshot))).toEqual(snapshot);
    expect(readWorkspaceUrlSnapshot(`?center=work&connection=remote&context=owner&run=frozen&page=files&item=${focus}`).contextFocus).toBeNull();
  });
  it("uses Home as the cold default and canonicalizes unrecognized destinations", () => {
    expect(readWorkspaceUrlSnapshot("")).toEqual(readWorkspaceUrlSnapshot("?center=retired&backend=old&job=old&task=old"));
    expect(readWorkspaceUrlSnapshot("").center).toBe("home");
  });
  it("round-trips global search, settings and Plugin selection without an owner", () => {
    for (const source of ["?center=search&q=long+query", "?center=settings&section=models", "?center=settings&section=plugins&plugin=research"]) {
      const selection = readWorkspaceUrlSnapshot(source);
      expect(readWorkspaceUrlSnapshot(buildWorkspaceSearch(selection))).toEqual(selection);
      expect(selection.contextTarget).toBeNull();
    }
  });
  it("opens legacy search links in the same modal and preserves exact Work ownership in overlay links", () => {
    expect(readWorkspaceUrlSnapshot("?center=search&q=note")).toMatchObject({ center: "home", searchOpen: true, searchQuery: "note" });
    const source = "?center=work&connection=remote&context=owner&run=run&page=conversation&item=" + encodeURIComponent(JSON.stringify({ kind: "message", channelId: "channel", messageId: "message" })) + "&search=1&q=note";
    const selection = readWorkspaceUrlSnapshot(source);
    const canonical = buildWorkspaceSearch(selection);
    expect(canonical).toContain("inference=run");
    expect(canonical).not.toContain("&run=");
    expect(readWorkspaceUrlSnapshot(canonical)).toEqual(selection);
    expect(selection).toMatchObject({ searchOpen: true, contextTarget: { connectionId: "remote", contextId: "owner", inferenceId: "run" }, contextFocus: { kind: "message", channelId: "channel", messageId: "message" } });
  });
  it("uses browser history for a pushed selection and preserves its state on canonical replacement", () => {
    window.history.replaceState(null, "", "/dashboard/");
    const selected = readWorkspaceUrlSnapshot("?center=work&connection=remote&context=owner&page=files");
    writeWorkspaceUrl(selected, "push", { hadPriorFocus: true });
    writeWorkspaceUrl(selected, "replace");
    expect(readWorkspaceHistoryState()).toEqual({ hadPriorFocus: true });
    expect(readWorkspaceUrlSnapshot(window.location.search)).toEqual(selected);
  });
  it("reads the retired browser-history marker and exposes the canonical Inference marker", () => {
    window.history.replaceState({ hadPriorFocus: true, runPageFromPreview: true }, "", "/dashboard/");
    expect(readWorkspaceHistoryState()).toEqual({ hadPriorFocus: true, inferencePageFromPreview: true });
  });
});

it("round-trips a receipt preview and canonicalizes the previous Results center", () => {
  const preview = { target: { connectionId: "remote", contextId: "owner", inferenceId: null }, focus: { kind: "receipt", workItemId: "exact-work" } };
  const selected = readWorkspaceUrlSnapshot(`?center=results&preview=${encodeURIComponent(JSON.stringify(preview))}`);
  expect(selected).toMatchObject({ center: "receipts", preview });
  expect(new URLSearchParams(buildWorkspaceSearch(selected)).get("center")).toBe("receipts");
});


it("keeps a retired briefing link's dates when opening Receipts", () => {
  const dated = { from: "2026-11-21", through: "2026-11-23" };
  for (const search of [
    "?center=briefing&from=2026-11-21&through=2026-11-23",
    "?center=home&from=2026-11-21&through=2026-11-23",
  ]) {
    const selected = readWorkspaceUrlSnapshot(search);
    expect(selected).toMatchObject({ center: "receipts", receiptDates: dated });
    expect(readWorkspaceUrlSnapshot(buildWorkspaceSearch(selected))).toEqual(selected);
  }
  expect(readWorkspaceUrlSnapshot("", "home", "#briefing-results").center).toBe("receipts");
});
