// @vitest-environment jsdom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { WorkspaceShellStoreProvider, useWorkspaceShellStore } from "./workspaceShellStore";
import { useWorkspaceNavigation } from "./useWorkspaceNavigation";
import type { ContextFocus } from "./contextTarget";
import { useWorkspaceStore } from "./workspaceStore";
import { readWorkspaceUrlSnapshot } from "./workspaceUrlState";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { queryKeys } from "@/infra/query/keys";

function withPersonal(connectionId: string, contextId: string) {
  const client = new QueryClient();
  client.setQueryData(queryKeys.personalContext(connectionId), { context_id: contextId, responsible: null });
  return client;
}

function PreviewProbe() {
  const navigation = useWorkspaceNavigation();
  return <><button data-preview onClick={() => navigation.openContext({ connectionId: "remote", contextId: "owner", inferenceId: null }, "progress", { kind: "submission", submissionId: "first" })}>Preview</button><button data-replace onClick={() => navigation.openContext({ connectionId: "remote", contextId: "another", inferenceId: null }, "progress", { kind: "submission", submissionId: "second" })}>Another result</button><button data-close onClick={navigation.closePreview}>Close</button></>;
}

it.each(["missing", "rejected", "throwing", "unavailable"])("closes by replacement when root navigation is %s without changing its source", async mode => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  window.history.replaceState(null, "", "/dashboard/?center=results");
  useWorkspaceStore.setState({ activeCenterKind: "receipts", selectedContextTarget: null, selectedContextPage: "progress", contextFocus: null, preview: null, searchOpen: false, searchQuery: "", selectedSettingsSection: null, selectedPluginTarget: null });
  const back = vi.fn(() => {
    if (mode === "throwing") throw new Error("Traversal unavailable");
    const rejected = Promise.reject(new Error("Traversal rejected"));
    return { committed: rejected, finished: rejected };
  });
  vi.stubGlobal("navigation", mode === "missing" ? undefined : { canGoBack: mode !== "unavailable", back });
  const container = document.createElement("div"); const root = createRoot(container);
  try {
    await act(async () => root.render(<WorkspaceShellStoreProvider><PreviewProbe /></WorkspaceShellStoreProvider>));
    await act(async () => container.querySelector<HTMLButtonElement>("[data-preview]")?.click());
    const historyLength = window.history.length;
    await act(async () => container.querySelector<HTMLButtonElement>("[data-close]")?.click());
    expect(useWorkspaceStore.getState().preview).toBeNull();
    expect(readWorkspaceUrlSnapshot(window.location.search)).toMatchObject({ center: "work", contextTarget: { connectionId: "remote", contextId: "owner", inferenceId: null }, contextPage: "progress", preview: null });
    expect(window.history.length).toBe(historyLength);
  } finally { await act(async () => root.unmount()); vi.unstubAllGlobals(); }
});

it("joins repeated pending dismissal and cannot clear a newer preview on late rejection", async () => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  window.history.replaceState(null, "", "/dashboard/?center=results");
  useWorkspaceStore.setState({ activeCenterKind: "receipts", selectedContextTarget: null, selectedContextPage: "progress", contextFocus: null, preview: null, searchOpen: false, searchQuery: "", selectedSettingsSection: null, selectedPluginTarget: null });
  let rejectTraversal: ((reason: Error) => void) | undefined;
  const finished = new Promise<void>((_resolve, reject) => { rejectTraversal = reject; });
  const back = vi.fn(() => ({ committed: Promise.resolve(), finished }));
  vi.stubGlobal("navigation", { canGoBack: true, back });
  const container = document.createElement("div"); const root = createRoot(container);
  try {
    await act(async () => root.render(<WorkspaceShellStoreProvider><PreviewProbe /></WorkspaceShellStoreProvider>));
    await act(async () => container.querySelector<HTMLButtonElement>("[data-preview]")?.click());
    await act(async () => { container.querySelector<HTMLButtonElement>("[data-close]")?.click(); container.querySelector<HTMLButtonElement>("[data-close]")?.click(); });
    expect(back).toHaveBeenCalledOnce();
    await act(async () => container.querySelector<HTMLButtonElement>("[data-replace]")?.click());
    const replacement = useWorkspaceStore.getState().preview;
    const replacementUrl = window.location.href;
    await act(async () => rejectTraversal?.(new Error("Earlier traversal aborted")));
    expect(useWorkspaceStore.getState().preview).toBe(replacement);
    expect(window.location.href).toBe(replacementUrl);
    expect(replacement?.target.contextId).toBe("another");
  } finally { await act(async () => root.unmount()); vi.unstubAllGlobals(); }
});

describe("native navigation commit", () => {
  beforeEach(() => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    window.history.replaceState(null, "", "/dashboard/");
    useWorkspaceStore.setState({ activeCenterKind: "home", selectedContextTarget: null, selectedContextPage: "progress", contextFocus: null, preview: null, searchQuery: "", searchOpen: false, selectedSettingsSection: null, selectedPluginTarget: null });
  });
  it("opens and submits Search without changing the current owner, and clears it on an exact result move", async () => {
    const target = { connectionId: "remote", contextId: "context", inferenceId: "run" };
    useWorkspaceStore.setState({ activeCenterKind: "work", selectedContextTarget: target, selectedContextPage: "records", contextFocus: { kind: "message", channelId: "channel", messageId: "message" } });
    function Navigation() { const navigation = useWorkspaceNavigation(); return <><button onClick={navigation.openSearch}>Search</button><button onClick={() => navigation.search("note")}>Submit</button><button onClick={() => navigation.openContext({ ...target, inferenceId: null }, "files", { kind: "file", root: "workspace", path: "note.md" })}>Result</button></>; }
    const container = document.createElement("div"); const root = createRoot(container);
    await act(async () => root.render(<WorkspaceShellStoreProvider><Navigation /></WorkspaceShellStoreProvider>));
    const original = useWorkspaceStore.getState().selectedContextTarget;
    await act(async () => container.querySelectorAll("button")[0]?.click());
    await act(async () => container.querySelectorAll("button")[1]?.click());
    expect(readWorkspaceUrlSnapshot(window.location.search)).toMatchObject({ searchOpen: true, searchQuery: "note", contextTarget: original, contextFocus: { kind: "message", channelId: "channel", messageId: "message" } });
    await act(async () => container.querySelectorAll("button")[2]?.click());
    expect(readWorkspaceUrlSnapshot(window.location.search)).toMatchObject({ searchOpen: false, contextTarget: { ...target, inferenceId: null }, contextFocus: { kind: "file", root: "workspace", path: "note.md" } });
    await act(async () => root.unmount());
  });
  it.each(["settings", "receipts", "history"] as const)("leaves a direct CodeRun body for global %s without previewing its inherited focus", async center => {
    const target = { connectionId: "remote", contextId: "owner", inferenceId: "run" };
    const focus = { kind: "code_run", codeRunId: "direct-code-run" } as const;
    const query = new URLSearchParams({ center: "work", connection: target.connectionId, context: target.contextId, inference: target.inferenceId, page: "records", item: JSON.stringify(focus) });
    window.history.replaceState(null, "", `/dashboard/?${query}`);
    useWorkspaceStore.setState({ activeCenterKind: "work", selectedContextTarget: target, selectedContextPage: "records", contextFocus: focus });
    function Navigation() { const navigation = useWorkspaceNavigation(); return <button onClick={() => navigation.openCenter(center)}>Global destination</button>; }
    const container = document.createElement("div"); const root = createRoot(container);
    try {
      await act(async () => root.render(<WorkspaceShellStoreProvider><Navigation /></WorkspaceShellStoreProvider>));
      await act(async () => container.querySelector("button")?.click());
      expect(readWorkspaceUrlSnapshot(window.location.search)).toMatchObject({ center, contextTarget: null, contextFocus: null, preview: null, searchOpen: false });
    } finally { await act(async () => root.unmount()); }
  });
  it("opens Search over a direct CodeRun body without treating its existing focus as a new evidence request", async () => {
    const target = { connectionId: "remote", contextId: "owner", inferenceId: "run" };
    const focus = { kind: "code_run", codeRunId: "direct-code-run" } as const;
    const query = new URLSearchParams({ center: "work", connection: target.connectionId, context: target.contextId, inference: target.inferenceId, page: "records", item: JSON.stringify(focus) });
    window.history.replaceState(null, "", `/dashboard/?${query}`);
    useWorkspaceStore.setState({ activeCenterKind: "work", selectedContextTarget: target, selectedContextPage: "records", contextFocus: focus });
    function Navigation() { const navigation = useWorkspaceNavigation(); return <button onClick={navigation.openSearch}>Search</button>; }
    const container = document.createElement("div"); const root = createRoot(container);
    try {
      await act(async () => root.render(<WorkspaceShellStoreProvider><Navigation /></WorkspaceShellStoreProvider>));
      await act(async () => container.querySelector("button")?.click());
      expect(readWorkspaceUrlSnapshot(window.location.search)).toMatchObject({ center: "work", contextTarget: target, contextPage: "records", contextFocus: focus, preview: null, searchOpen: true });
    } finally { await act(async () => root.unmount()); }
  });
  it("previews the exact remote CodeRun without selecting its owner and clears it on a global move", async () => {
    const target = { connectionId: "remote", contextId: "context:one", inferenceId: "run:opaque" };
    function Navigation() {
      const navigation = useWorkspaceNavigation();
      return <><button onClick={() => navigation.openContext(target, "records", { kind: "code_run", codeRunId: "step:exact" })}>Evidence</button><button onClick={() => navigation.openCenter("settings")}>Settings</button></>;
    }
    const container = document.createElement("div");
    const root = createRoot(container);
    await act(async () => root.render(<WorkspaceShellStoreProvider><Navigation /></WorkspaceShellStoreProvider>));
    await act(async () => container.querySelectorAll("button")[0]?.click());
    expect(useWorkspaceStore.getState().selectedContextTarget).toBeNull();
    expect(readWorkspaceUrlSnapshot(window.location.search)).toMatchObject({ center: "home", contextTarget: null, contextFocus: null, preview: { target, focus: { kind: "code_run", codeRunId: "step:exact" } } });
    await act(async () => container.querySelectorAll("button")[1]?.click());
    expect(useWorkspaceStore.getState().selectedContextTarget).toBeNull();
    expect(readWorkspaceUrlSnapshot(window.location.search)).toMatchObject({ center: "settings", contextTarget: null, contextFocus: null });
    await act(async () => root.unmount());
  });
});

it("opens a Personal Agent decision in the chat column without replacing the current body or URL", async () => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  useWorkspaceStore.setState({ activeCenterKind: "work", selectedContextTarget: { connectionId: "native", contextId: "body-owner", inferenceId: null }, selectedContextPage: "progress", contextFocus: null });
  const location = window.location.href;
  function Decision() {
    const navigation = useWorkspaceNavigation(); const shell = useWorkspaceShellStore();
    return <><main><h1>Current work body</h1></main><button onClick={() => navigation.openContext({ connectionId: "remote", contextId: "personal", inferenceId: null }, "conversation", { kind: "message", channelId: "recorded-channel", messageId: "recorded-question" })}>Review decision</button>{shell.conversationRequest === null ? null : <aside aria-label="Selected conversation"><span>{shell.conversationRequest.target.connectionId}/{shell.conversationRequest.target.contextId}</span><span>{shell.conversationRequest.focus?.kind === "message" ? shell.conversationRequest.focus.channelId + "/" + shell.conversationRequest.focus.messageId : ""}</span></aside>}</>;
  }
  const container = document.createElement("div"); const root = createRoot(container);
  await act(async () => root.render(<QueryClientProvider client={withPersonal("remote", "personal")}><WorkspaceShellStoreProvider><Decision /></WorkspaceShellStoreProvider></QueryClientProvider>));
  await act(async () => container.querySelector<HTMLButtonElement>("button")?.click());
  expect(container.querySelector("main h1")?.textContent).toBe("Current work body");
  expect(container.querySelector("aside")?.textContent).toBe("remote/personalrecorded-channel/recorded-question");
  expect(useWorkspaceStore.getState().selectedContextTarget?.contextId).toBe("body-owner");
  expect(window.location.href).toBe(location);
  await act(async () => root.unmount());
});

it("opens a workspace conversation in the chat column with that workspace's page in the center", async () => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  useWorkspaceStore.setState({ activeCenterKind: "home", selectedContextTarget: null, selectedContextPage: "progress", contextFocus: null, preview: null, searchOpen: false });
  function Open() {
    const navigation = useWorkspaceNavigation(); const shell = useWorkspaceShellStore();
    return <><button onClick={() => navigation.openContext({ connectionId: "remote", contextId: "workspace", inferenceId: null }, "conversation", { kind: "channel", channelId: "operator" })}>Open</button>{shell.conversationRequest === null ? null : <aside data-request={JSON.stringify(shell.conversationRequest)} />}</>
  }
  const container = document.createElement("div"); const root = createRoot(container);
  await act(async () => root.render(<QueryClientProvider client={withPersonal("remote", "personal")}><WorkspaceShellStoreProvider><Open /></WorkspaceShellStoreProvider></QueryClientProvider>));
  await act(async () => container.querySelector<HTMLButtonElement>("button")?.click());
  expect(JSON.parse(container.querySelector("aside")?.getAttribute("data-request") ?? "null")).toMatchObject({ target: { connectionId: "remote", contextId: "workspace", inferenceId: null }, focus: { kind: "channel", channelId: "operator" } });
  expect(useWorkspaceStore.getState()).toMatchObject({ activeCenterKind: "work", selectedContextTarget: { connectionId: "remote", contextId: "workspace", inferenceId: null }, selectedContextPage: "progress", contextFocus: null });
  expect(readWorkspaceUrlSnapshot(window.location.search)).toMatchObject({ center: "work", contextPage: "progress", contextFocus: null });
  await act(async () => root.unmount());
});

it.each([
  { focus: { kind: "work_item" as const, workItemId: "work-source" }, modal: true },
  { focus: { kind: "event" as const, eventId: "event-source", activityId: null }, modal: true },
  { focus: { kind: "code_run" as const, codeRunId: "code-run-source" }, modal: true },
  { focus: { kind: "file" as const, root: "workspace" as const, path: "notes.txt" }, modal: false },
])("opens a Personal Agent message from $focus.kind while preserving body evidence and history depth", async ({ focus, modal }) => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  const target = { connectionId: "native", contextId: "body-owner", inferenceId: focus.kind === "code_run" ? "recorded-run" : null };
  useWorkspaceStore.setState({ activeCenterKind: "work", selectedContextTarget: target, selectedContextPage: focus.kind === "file" ? "files" : focus.kind === "code_run" ? "records" : "progress", contextFocus: focus });
  window.history.replaceState(null, "", `/dashboard/ui?center=work&connection=native&context=body-owner&item=${encodeURIComponent(JSON.stringify(focus))}`);
  const historyDepth = window.history.length;
  function Reference() {
    const navigation = useWorkspaceNavigation();
    return <button onClick={() => navigation.openContext({ connectionId: "native", contextId: "personal", inferenceId: null }, "conversation", { kind: "message", channelId: "channel", messageId: "message" })}>Open cited message</button>;
  }
  const container = document.createElement("div"); const root = createRoot(container);
  await act(async () => root.render(<QueryClientProvider client={withPersonal("native", "personal")}><WorkspaceShellStoreProvider><Reference /></WorkspaceShellStoreProvider></QueryClientProvider>));
  await act(async () => container.querySelector<HTMLButtonElement>("button")?.click());
  expect(useWorkspaceStore.getState().selectedContextTarget).toEqual(target);
  expect(useWorkspaceStore.getState().contextFocus).toEqual(modal ? null : focus);
  expect(window.history.length).toBe(historyDepth);
  await act(async () => root.unmount());
});

it.each([
  { kind: "event", eventId: "event", activityId: "activity" },
  { kind: "work_item", workItemId: "plan" },
  { kind: "resource", resourceId: "artifact" },
  { kind: "application", applicationId: "application" },
  { kind: "code_run", codeRunId: "code_run" },
  { kind: "memory", path: "notes" },
] satisfies ContextFocus[])("opens $kind evidence over a searched Activity origin without selecting its owner", async focus => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  const history = { kind: "history" as const, filter: "all" as const, range: "week" as const, workItemId: null, eventId: null };
  useWorkspaceStore.setState({ activeCenterKind: "history", selectedContextTarget: null, selectedContextPage: "progress", contextFocus: history, preview: null, searchOpen: true, searchQuery: "source", selectedSettingsSection: null, selectedPluginTarget: null });
  const target = { connectionId: "remote", contextId: "evidence-owner", inferenceId: focus.kind === "code_run" ? "recorded-run" : null };
  function Evidence() { const navigation = useWorkspaceNavigation(); return <button onClick={() => navigation.openContext(target, "records", focus)}>Evidence</button>; }
  const container = document.createElement("div"); const root = createRoot(container);
  await act(async () => root.render(<WorkspaceShellStoreProvider><Evidence /></WorkspaceShellStoreProvider>));
  await act(async () => container.querySelector("button")?.click());
  expect(readWorkspaceUrlSnapshot(window.location.search)).toMatchObject({ center: "history", contextTarget: null, contextFocus: history, searchOpen: true, searchQuery: "source", preview: { target, focus } });
  await act(async () => root.unmount());
});

it("opens a dated Work receipt above Receipts and keeps its date and recipient", async () => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  const dates = { from: "2026-11-21", through: "2026-11-23" };
  window.history.replaceState(null, "", "/dashboard/?center=receipts&from=2026-11-21&through=2026-11-23");
  useWorkspaceStore.setState({ activeCenterKind: "receipts", selectedContextTarget: null, selectedContextPage: "progress", contextFocus: null, preview: null, receiptDates: dates });
  const target = { connectionId: "remote", contextId: "owner", inferenceId: null };
  const focus = { kind: "receipt" as const, workItemId: "report" };
  const container = document.createElement("div");
  const mounted = createRoot(container);
  function Probe() {
    const { openContext } = useWorkspaceNavigation();
    return <button onClick={() => openContext(target, "progress", focus)}>Open</button>;
  }
  try {
    await act(async () => mounted.render(<WorkspaceShellStoreProvider><Probe /></WorkspaceShellStoreProvider>));
    await act(async () => container.querySelector("button")?.click());
    expect(readWorkspaceUrlSnapshot(window.location.search)).toMatchObject({
      center: "receipts", contextTarget: null, receiptDates: dates, preview: { target, focus },
    });
  } finally {
    await act(async () => mounted.unmount());
    useWorkspaceStore.setState({ receiptDates: null });
  }
});
