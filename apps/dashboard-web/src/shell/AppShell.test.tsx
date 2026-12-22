// @vitest-environment jsdom
import { act, type ReactNode } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { useWorkspaceNavigation } from "@/app/useWorkspaceNavigation";
import { useWorkspaceStore } from "@/app/workspaceStore";
import { WorkspaceShellStoreProvider, useWorkspaceShellStore } from "@/app/workspaceShellStore";
import { readWorkspaceUrlSnapshot } from "@/app/workspaceUrlState";
import { AppShell } from "./AppShell";
const state = vi.hoisted(() => ({ pushNotice: vi.fn(), update: undefined as object | undefined }));
vi.mock("@/app/useProductUpdateSummary", () => ({ useProductUpdateSummary: () => ({ data: state.update }) }));
vi.mock("@/app/centerPages", () => ({ resolveBuiltinCenterPage: (center: string) => ({ component: () => <main data-center={center}>Page</main>, preload: () => Promise.resolve() }) }));
vi.mock("@/app/DesktopRuntimeGate", () => ({ DesktopRuntimeGate: ({ children }: { children: ReactNode }) => <>{children}</> }));
vi.mock("@/app/ClientConnectionGate", () => ({ ClientConnectionGate: ({ children }: { children: ReactNode }) => <>{children}</> }));
vi.mock("@/app/SetupRouteGate", () => ({ SetupRouteGate: ({ children }: { children: ReactNode }) => <>{children}</> }));
vi.mock("@/domains/setup/setupStatusQuery", () => ({ useSetupStatusQuery: () => ({ data: { phase: "complete" } }) }));
vi.mock("@/app/NativeInteractionNotifications", () => ({ NativeInteractionNotificationConnections: () => null }));
vi.mock("@/app/noticeStore", () => ({ NoticeStoreProvider: ({ children }: { children: ReactNode }) => <>{children}</>, useNoticeStore: () => ({ pushNotice: state.pushNotice }) }));
vi.mock("./PersonalProductShell", () => ({ PersonalProductShell: ({ children }: { children: ReactNode }) => <div data-shell="personal">{children}</div> }));
vi.mock("@/domains/personal/ContextDetailLayer", () => ({ ContextDetailLayer: ({ target, focus }: { target: object; focus: object | null }) => focus === null ? null : <aside data-detail={JSON.stringify({ target, focus })} /> }));
vi.mock("./DialogLayer", () => ({ DialogLayer: () => null }));
vi.mock("./NoticeOverlay", () => ({ NoticeOverlay: () => null }));
let root: ReturnType<typeof createRoot> | null = null;
function NavigationProbe() {
  const { openContext, openCenter, closePreview, goBack, goForward } = useWorkspaceNavigation();
  const shell = useWorkspaceShellStore();
  return <><output data-setup-open={String(shell.setupOverlayOpen)} data-conversation={JSON.stringify(shell.conversationRequest)} /><button data-preview onClick={() => openContext({ connectionId: "remote", contextId: "artifact-owner", inferenceId: null }, "progress", { kind: "submission", submissionId: "report" })}>Preview</button><button data-close-preview onClick={closePreview}>Close preview</button><button data-move onClick={() => openContext({ connectionId: "remote", contextId: "second", inferenceId: "second-run" }, "files")}>Move</button><button data-settings onClick={() => openCenter("settings")}>Settings</button><button data-back onClick={goBack}>Back</button><button data-forward onClick={goForward}>Forward</button></>;
}
async function mount(search = "") {
  window.history.replaceState(null, "", `/dashboard/app/${search}`);
  const container = document.createElement("div"); root = createRoot(container);
  await act(async () => root?.render(<WorkspaceShellStoreProvider><AppShell /><NavigationProbe /></WorkspaceShellStoreProvider>));
  return container;
}
beforeEach(() => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true; state.update = undefined; state.pushNotice.mockReset();
  vi.stubGlobal("navigation", { canGoBack: true, back: () => { window.history.back(); return { committed: Promise.resolve(), finished: Promise.resolve() }; } });
  useWorkspaceStore.setState({ activeCenterKind: "home", selectedContextTarget: null, selectedContextPage: "progress", contextFocus: null, searchQuery: "", selectedSettingsSection: null, selectedPluginTarget: null });
});
afterEach(() => { if (root !== null) act(() => root?.unmount()); root = null; vi.unstubAllGlobals(); });
describe("native AppShell navigation and startup", () => {
  it("opens a result over its owning Overview and restores the earlier location through history", async () => {
    const container = await mount("?center=results&search=1&q=report");
    const origin = window.location.search;
    await act(async () => container.querySelector<HTMLButtonElement>("[data-preview]")?.click());
    const preview = { target: { connectionId: "remote", contextId: "artifact-owner", inferenceId: null }, focus: { kind: "submission", submissionId: "report" } };
    expect(readWorkspaceUrlSnapshot(window.location.search)).toMatchObject({ center: "work", contextTarget: preview.target, contextPage: "progress", preview, searchOpen: false });
    const traverse = async (selector: string) => act(async () => {
      const restored = new Promise<void>(resolve => window.addEventListener("popstate", () => resolve(), { once: true }));
      container.querySelector<HTMLButtonElement>(selector)?.click();
      await restored;
    });
    await traverse("[data-back]");
    expect(window.location.search).toBe(origin);
    expect(useWorkspaceStore.getState().preview).toBeNull();
    await traverse("[data-forward]");
    expect(useWorkspaceStore.getState().preview).toEqual(preview);
    await traverse("[data-close-preview]");
    expect(window.location.search).toBe(origin);
    expect(useWorkspaceStore.getState().activeCenterKind).toBe("receipts");
    expect(useWorkspaceStore.getState().selectedContextTarget).toBeNull();
  });
  it("restores an old workspace Conversation URL as its overview with the thread in the chat column", async () => {
    const search = "?center=work&connection=remote&context=first&inference=first-run&page=conversation&item=%7B%22kind%22%3A%22thread%22%2C%22channelId%22%3A%22opaque-channel%22%2C%22messageId%22%3A%22opaque-thread%22%7D";
    const container = await mount(search);
    expect(readWorkspaceUrlSnapshot(window.location.search)).toMatchObject({ center: "work", contextTarget: { connectionId: "remote", contextId: "first", inferenceId: null }, contextPage: "progress", contextFocus: null });
    expect(JSON.parse(container.querySelector("output")?.getAttribute("data-conversation") ?? "null")).toMatchObject({ target: { connectionId: "remote", contextId: "first", inferenceId: null }, focus: { kind: "thread", channelId: "opaque-channel", messageId: "opaque-thread" } });
  });
  it("hydrates an exact CodeRun focus into the one Context detail layer", async () => {
    const container = await mount("?center=work&connection=remote&context=owner&inference=run&page=records&item=%7B%22kind%22%3A%22code_run%22%2C%22codeRunId%22%3A%22opaque-code-run%22%7D");
    const detail = container.querySelector<HTMLElement>("[data-detail]");
    expect(JSON.parse(detail?.dataset.detail ?? "null")).toEqual({ target: { connectionId: "remote", contextId: "owner", inferenceId: "run" }, focus: { kind: "code_run", codeRunId: "opaque-code-run" } });
    expect(container.querySelectorAll("[data-shell]")).toHaveLength(1);
  });
  it("clears Context detail ownership when navigating to global Settings", async () => {
    const container = await mount("?center=work&connection=remote&context=owner&inference=run&page=records&item=%7B%22kind%22%3A%22code_run%22%2C%22codeRunId%22%3A%22opaque-code-run%22%7D");
    await act(async () => container.querySelector<HTMLButtonElement>("[data-settings]")?.click());
    expect(container.querySelector("[data-detail]")).toBeNull();
    expect(readWorkspaceUrlSnapshot(window.location.search).contextTarget).toBeNull();
  });
  it("normalizes a setup deep link to Home and opens its setup overlay", async () => {
    const container = await mount("?center=setup");
    expect(readWorkspaceUrlSnapshot(window.location.search).center).toBe("home");
    expect(container.querySelector("output")?.dataset.setupOpen).toBe("true");
  });
  it("restores setup state through the same popstate path", async () => {
    const container = await mount();
    await act(async () => { window.history.replaceState(null, "", "/dashboard/app/?center=setup"); window.dispatchEvent(new PopStateEvent("popstate")); });
    expect(container.querySelector("output")?.dataset.setupOpen).toBe("true");
    expect(readWorkspaceUrlSnapshot(window.location.search).center).toBe("home");
  });
  it("announces an available product update once for one shell lifetime", async () => {
    state.update = { status: "available", current_product_version: "0.0.1", current_backend_version: "0.0.1", latest_product_version: "0.0.2", detail: "Perdura 0.0.2 is available.", guided_upgrade: { title: "Upgrade", summary: "Follow the guide.", steps: ["Upgrade."], primary_command: null, primary_url: null } };
    const container = await mount();
    await act(async () => container.querySelector<HTMLButtonElement>("[data-move]")?.click());
    expect(state.pushNotice).toHaveBeenCalledTimes(1);
  });
  it("defers the startup upgrade notice until the restored event dialog closes", async () => {
    state.update = { status: "available", current_product_version: "0.0.1", current_backend_version: "0.0.1", latest_product_version: "0.0.2", detail: "Perdura 0.0.2 is available." };
    const item = encodeURIComponent(JSON.stringify({ kind: "event", eventId: "continuation", activityId: null }));
    const container = await mount(`?center=work&connection=local&context=owner&page=records&item=${item}`);
    expect(container.querySelector("[data-detail]")).not.toBeNull();
    expect(state.pushNotice).not.toHaveBeenCalled();
    await act(async () => container.querySelector<HTMLButtonElement>("[data-settings]")?.click());
    expect(state.pushNotice).toHaveBeenCalledTimes(1);
  });
});

it("commits repeated destinations and hydrates actual Back/Forward through the same navigation authority", async () => {
  const container = await mount();
  const settings = container.querySelector<HTMLButtonElement>("[data-settings]");
  await act(async () => settings?.click());
  const first = useWorkspaceStore.getState().navigationRevision;
  await act(async () => settings?.click());
  expect(useWorkspaceStore.getState().navigationRevision).toBeGreaterThan(first);
  await act(async () => container.querySelector<HTMLButtonElement>("[data-move]")?.click());
  const beforeBack = useWorkspaceStore.getState().navigationRevision;
  await act(async () => {
    const restored = new Promise<void>((resolve) => window.addEventListener("popstate", () => resolve(), { once: true }));
    container.querySelector<HTMLButtonElement>("[data-back]")?.click(); await restored;
  });
  expect(useWorkspaceStore.getState().activeCenterKind).toBe("settings");
  expect(useWorkspaceStore.getState().navigationRevision).toBeGreaterThan(beforeBack);
  const beforeForward = useWorkspaceStore.getState().navigationRevision;
  await act(async () => {
    const restored = new Promise<void>((resolve) => window.addEventListener("popstate", () => resolve(), { once: true }));
    container.querySelector<HTMLButtonElement>("[data-forward]")?.click(); await restored;
  });
  expect(useWorkspaceStore.getState().selectedContextTarget?.contextId).toBe("second");
  expect(useWorkspaceStore.getState().navigationRevision).toBeGreaterThan(beforeForward);
});
