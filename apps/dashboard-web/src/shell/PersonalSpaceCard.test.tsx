// @vitest-environment jsdom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { DashboardRuntimeAccountUsageView, DashboardSandboxView } from "@/generated/ui/schemas";
import { ClientConnectionKind } from "@/infra/platform/connectionBook";
import { t } from "@/infra/i18n/t";
import { PersonalSpaceCard } from "./PersonalSpaceCard";
import { PersonalWorkspaceFrame } from "./PersonalWorkspaceFrame";
import { setInstanceStatusAlertThreshold } from "./instanceStatusThreshold";

let activeConnection: { id: string; label: string; kind: ClientConnectionKind } | null = null;
let sectionQueryState: { isPending: boolean; isError: boolean; data?: { account_usage: DashboardRuntimeAccountUsageView; diagnostics: { messages: string[]; sandbox: DashboardSandboxView } } } = { isPending: false, isError: false };
let streamConnected = true;
let retryingRead = false;
const openCenterSpy = vi.fn();
const refetchSpy = vi.fn();
vi.mock("@/app/providers", () => ({ useAppServices: () => ({ api: { rootUrl: () => "https://space.example" } }) }));
vi.mock("@/app/useApiReconnecting", () => ({ useApiReconnecting: () => retryingRead }));
vi.mock("@/app/NativeProjectionReconciler", () => ({ useConnectionProjectionStatus: () => streamConnected }));
vi.mock("@/app/clientConnectionState", () => ({ useClientConnectionState: () => ({ activeConnection }) }));
vi.mock("@/infra/query/backendSectionQuery", () => ({ useBackendSectionQuery: () => ({ ...sectionQueryState, refetch: refetchSpy }) }));
vi.mock("@/app/useWorkspaceNavigation", () => ({ useWorkspaceNavigation: () => ({ openCenter: openCenterSpy }) }));

function accountUsage(windows: DashboardRuntimeAccountUsageView["windows"] = [{ label: "Session", used_percent: 38, reset_at: null, detail: "Resets tonight" }]): { account_usage: DashboardRuntimeAccountUsageView; diagnostics: { messages: string[]; sandbox: DashboardSandboxView } } {
  return { diagnostics: { messages: [], sandbox: { state: "available", command: null, requires_sudo: false } }, account_usage: { model_name: "codex", provider: "openai-codex", supported: true, access_mode: "local_subscription", access_ready: true, title: "Account limits", plan: "Pro", lines: [], windows, error: null } };
}
async function render() {
  const container = document.createElement("div"); document.body.appendChild(container);
  const root = createRoot(container); await act(async () => root.render(<PersonalSpaceCard />));
  const quota = () => container.querySelector<HTMLButtonElement>(".personal-space-settings")!;
  return { container, root, quota };
}
async function focus(button: HTMLButtonElement) { await act(async () => button.focus()); }
function details() { return document.querySelector<HTMLElement>('[role="tooltip"]'); }

describe("PersonalSpaceCard", () => {
  beforeEach(() => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    vi.stubGlobal("ResizeObserver", class { observe() {} unobserve() {} disconnect() {} });
    window.localStorage.clear(); streamConnected = true; retryingRead = false;
    activeConnection = { id: "local", label: "Local", kind: ClientConnectionKind.Local };
    sectionQueryState = { isPending: false, isError: false, data: accountUsage() };
    openCenterSpy.mockClear(); refetchSpy.mockClear();
  });
  afterEach(() => { document.body.innerHTML = ""; });

  it("opens Settings directly from the complete connection row", async () => {
    const { container, root } = await render();
    const settings = container.querySelector<HTMLButtonElement>(".personal-space-settings")!;
    expect(settings.textContent).toContain(t("shell.sidebarNav.localConnection"));
    await act(async () => settings.click());
    expect(openCenterSpy).toHaveBeenCalledWith("settings");
    await act(async () => root.unmount());
  });
  it("keeps a long observed connection name available in the Settings control", async () => {
    activeConnection = { id: "remote", label: "Observed connection ".repeat(8), kind: ClientConnectionKind.Remote };
    const { container, root } = await render();
    expect(container.querySelector(".personal-space-connection")?.textContent).toBe(activeConnection.label);
    expect(container.querySelector(".personal-space-settings")?.getAttribute("aria-label")).toContain(activeConnection.label);
    await act(async () => root.unmount());
  });
  it("uses only the provider-ordered first window for its one bar", async () => {
    sectionQueryState.data = accountUsage([{ label: "Session", used_percent: 38, reset_at: null, detail: null }, { label: "Weekly", used_percent: 100, reset_at: null, detail: null }]);
    const { container, root } = await render();
    expect(container.querySelectorAll('[role="meter"]')).toHaveLength(1);
    expect(container.querySelector(".personal-space-percent")?.textContent).toBe("62%");
    expect(container.querySelector('[role="meter"]')?.getAttribute("aria-valuenow")).toBe("62");
    expect(container.querySelector('[role="meter"]')?.getAttribute("aria-label")).toBe(t("shell.sidebarNav.limitsMeter", { window: "Session" }));
    expect(container.querySelectorAll("button")).toHaveLength(1);
    await act(async () => root.unmount());
  });
  it("keeps an unknown first window neutral even when the next one is known", async () => {
    sectionQueryState.data = accountUsage([{ label: "Session", used_percent: null, reset_at: null, detail: null }, { label: "Weekly", used_percent: 100, reset_at: null, detail: null }]);
    const { container, root } = await render();
    expect(container.querySelector(".personal-space-quota [role]")?.getAttribute("role")).toBe("img");
    expect(container.querySelector(".personal-space-percent")).toBeNull();
    await act(async () => root.unmount());
  });
  it("reveals every real window and reset on keyboard focus without fetching", async () => {
    sectionQueryState.data = accountUsage([{ label: "Session", used_percent: 38, reset_at: null, detail: "Resets tonight" }, { label: "Weekly", used_percent: 100, reset_at: null, detail: null }, { label: "Weekly (Opus)", used_percent: null, reset_at: null, detail: null }]);
    const { root, quota } = await render(); await focus(quota());
    expect(details()?.textContent).toContain("62% left");
    expect(details()?.textContent).toContain("0% left");
    expect(details()?.textContent).toContain("Resets tonight");
    expect(details()?.textContent).toContain("Unavailable");
    expect(document.querySelectorAll(".personal-space-quota-window")).toHaveLength(3);
    expect(refetchSpy).toHaveBeenCalledTimes(0);
    await act(async () => root.unmount());
  });
  it("opens details on hover", async () => {
    const { root, quota } = await render();
    await act(async () => quota().dispatchEvent(new MouseEvent("pointerover", { bubbles: true })));
    expect(quota().getAttribute("aria-expanded")).toBe("true");
    await act(async () => root.unmount());
  });
  it("keeps details readable while the pointer crosses onto the popover padding", async () => {
    const { root, quota } = await render();
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
    try {
      await act(async () => quota().dispatchEvent(new MouseEvent("pointerover", { bubbles: true })));
      const surface = details()!;
      await act(async () => quota().dispatchEvent(new MouseEvent("pointerout", { bubbles: true, relatedTarget: surface })));
      await act(async () => surface.dispatchEvent(new MouseEvent("pointerover", { bubbles: true, relatedTarget: quota() })));
      await act(async () => { await vi.advanceTimersByTimeAsync(250); });
      expect(details()).toBe(surface);
      await act(async () => surface.dispatchEvent(new MouseEvent("pointerout", { bubbles: true, relatedTarget: document.body })));
      await act(async () => { await vi.advanceTimersByTimeAsync(250); });
      expect(details()).toBeNull();
    } finally { await act(async () => root.unmount()); vi.useRealTimers(); }
  });
  it("opens Settings on the first activation of its quota area", async () => {
    const { container, root } = await render();
    const touchEnter = new MouseEvent("pointerover", { bubbles: true });
    Object.defineProperty(touchEnter, "pointerType", { value: "touch" });
    await act(async () => container.querySelector<HTMLElement>(".personal-space-quota")!.dispatchEvent(touchEnter));
    expect(details()).toBeNull();
    await act(async () => container.querySelector<HTMLElement>(".personal-space-quota")!.click());
    expect(openCenterSpy).toHaveBeenCalledExactlyOnceWith("settings");
    expect(details()).toBeNull();
    await act(async () => root.unmount());
  });
  it("dismisses on Escape", async () => {
    const { root, quota } = await render(); await focus(quota());
    await act(async () => quota().dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true })));
    expect(quota().getAttribute("aria-expanded")).toBe("false");
    await act(async () => root.unmount());
  });
  it("dismisses the focused quota before its containing navigation drawer", async () => {
    const container = document.createElement("div"); document.body.appendChild(container);
    const root = createRoot(container);
    await act(async () => root.render(<PersonalWorkspaceFrame navigationRevision={0} title={null} chatToggle={null} panel={null} panelWidth={390} inlineConversation={false} sidebar={() => <PersonalSpaceCard />}>Main content</PersonalWorkspaceFrame>));
    try {
      const navigation = container.querySelector<HTMLButtonElement>(".personal-product-navigation-toggle")!;
      await act(async () => navigation.click());
      const quota = container.querySelector<HTMLButtonElement>(".personal-space-settings")!;
      await focus(quota);
      await act(async () => quota.dispatchEvent(new KeyboardEvent("keydown", { key: "ArrowDown", bubbles: true })));
      expect(quota.getAttribute("aria-expanded")).toBe("true");
      await act(async () => quota.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true })));
      expect(details()).toBeNull();
      expect(navigation.getAttribute("aria-expanded")).toBe("true");
      expect(document.activeElement).toBe(quota);
      await act(async () => quota.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true })));
      expect(navigation.getAttribute("aria-expanded")).toBe("false");
      expect(document.activeElement).toBe(navigation);
    } finally { await act(async () => root.unmount()); }
  });
  it.each([".personal-product-navigation-close", ".personal-product-navigation-scrim"])("returns focus to the drawer opener after explicit close through %s", async selector => {
    const container = document.createElement("div"); document.body.appendChild(container);
    const root = createRoot(container);
    await act(async () => root.render(<PersonalWorkspaceFrame navigationRevision={0} title={null} chatToggle={null} panel={null} panelWidth={390} inlineConversation={false} sidebar={closeNavigation => <>{closeNavigation}<PersonalSpaceCard /></>}>Main content</PersonalWorkspaceFrame>));
    try {
      const navigation = container.querySelector<HTMLButtonElement>(".personal-product-navigation-toggle")!;
      await act(async () => navigation.click());
      const close = container.querySelector<HTMLButtonElement>(selector)!;
      await focus(close);
      await act(async () => close.click());
      expect(navigation.getAttribute("aria-expanded")).toBe("false");
      expect(document.activeElement).toBe(navigation);
    } finally { await act(async () => root.unmount()); }
  });
  it("dismisses on outside press", async () => {
    const { root, quota } = await render(); await focus(quota());
    await act(async () => document.body.dispatchEvent(new MouseEvent("pointerdown", { bubbles: true })));
    expect(quota().getAttribute("aria-expanded")).toBe("false");
    await act(async () => root.unmount());
  });
  it("dismisses when keyboard focus leaves the bar", async () => {
    const { container, root, quota } = await render(); await focus(quota());
    const outside = document.createElement("button"); container.appendChild(outside);
    await focus(outside);
    expect(quota().getAttribute("aria-expanded")).toBe("false");
    await act(async () => root.unmount());
  });
  it("closes details when the selected connection changes", async () => {
    const { root, quota } = await render(); await focus(quota());
    activeConnection = { id: "remote", label: "Other", kind: ClientConnectionKind.Remote };
    await act(async () => root.render(<PersonalSpaceCard />));
    expect(quota().getAttribute("aria-expanded")).toBe("false");
    await act(async () => root.unmount());
  });
  it("does not reopen old details when returning to a prior connection", async () => {
    const { root, quota } = await render(); await focus(quota());
    activeConnection = { id: "remote", label: "Other", kind: ClientConnectionKind.Remote };
    await act(async () => root.render(<PersonalSpaceCard />));
    activeConnection = { id: "local", label: "Local", kind: ClientConnectionKind.Local };
    await act(async () => root.render(<PersonalSpaceCard />));
    expect(quota().getAttribute("aria-expanded")).toBe("false");
    await act(async () => root.unmount());
  });
  it("closes details when the default model changes", async () => {
    const { root, quota } = await render(); await focus(quota());
    sectionQueryState.data = accountUsage(); sectionQueryState.data.account_usage.model_name = "claude";
    await act(async () => root.render(<PersonalSpaceCard />));
    expect(quota().getAttribute("aria-expanded")).toBe("false");
    await act(async () => root.unmount());
  });
  it.each([
    ["loading", t("shell.sidebarNav.limitsLoading")],
    ["unsupported", t("shell.sidebarNav.limitsUnsupported")],
    ["setup", t("shell.sidebarNav.limitsNeedSetup")],
    ["error", t("shell.sidebarNav.limitsUnavailable")],
    ["empty", t("shell.sidebarNav.limitsUnavailable")],
    ["absent", t("shell.sidebarNav.limitsUnavailable")],
  ])("reports %s in its accessible quota label and details without inventing a quota", async (state, expectedStatus) => {
    const data = accountUsage();
    if (state === "unsupported") data.account_usage.supported = false;
    if (state === "setup") data.account_usage.access_ready = false;
    if (state === "error") data.account_usage.error = "provider diagnostic";
    if (state === "empty") data.account_usage.windows = [];
    sectionQueryState = { isPending: state === "loading", isError: false, data: state === "absent" ? undefined : data };
    const { container, root, quota } = await render();
    expect(container.querySelector(".personal-space-quota [role]")?.getAttribute("role")).toBe("img");
    expect(container.querySelector(".personal-space-quota [role]")?.getAttribute("aria-label")).toBe(expectedStatus);
    await focus(quota()); expect(details()?.querySelector('[role="status"]')?.textContent).toBe(expectedStatus);
    await act(async () => root.unmount());
  });
  it("retains cached limits and names a failed refresh in details", async () => {
    sectionQueryState.isError = true;
    const { container, root, quota } = await render(); await focus(quota());
    expect(container.querySelector('[role="meter"]')?.getAttribute("aria-valuenow")).toBe("62");
    expect(details()?.textContent).toContain(t("shell.sidebarNav.limitsRefreshFailed"));
    await act(async () => root.unmount());
  });
  it.each([
    ["missing default", null],
    ["unregistered default", "missing-model"],
    ["missing provider", "configured-model"],
  ])("reports %s as setup required when capability was not evaluated", async (_state, modelName) => {
    sectionQueryState.data = { diagnostics: accountUsage().diagnostics, account_usage: {
      model_name: modelName, supported: false, access_mode: "none",
      access_ready: false, plan: null, lines: [], windows: [],
      error: "The default model configuration is incomplete.",
    } };
    const { container, root, quota } = await render();
    expect(container.querySelector(".personal-space-quota [role]")?.getAttribute("aria-label")).toBe(t("shell.sidebarNav.limitsNeedSetup"));
    await focus(quota());
    expect(details()?.querySelector('[role="status"]')?.textContent).toBe(t("shell.sidebarNav.limitsNeedSetup"));
    await act(async () => root.unmount());
  });
  it.each(["read", "stream"])("keeps observed quota during %s reconnection", async source => {
    retryingRead = source === "read"; streamConnected = source !== "stream";
    const { container, root } = await render();
    expect(container.querySelector('[role="status"]')?.textContent).toBe(t("app.apiCredential.reconnecting"));
    expect(container.querySelector('[role="meter"]')?.getAttribute("aria-valuenow")).toBe("62");
    await act(async () => root.unmount());
  });
  it("applies the configured warning threshold to the primary bar", async () => {
    setInstanceStatusAlertThreshold(60); sectionQueryState.data = accountUsage([{ label: "Session", used_percent: 65, reset_at: null, detail: null }]);
    const { container, root } = await render();
    expect(container.querySelector(".capacity-meter-fill.is-warn")).not.toBeNull();
    await act(async () => root.unmount());
  });
  it("removes open details when the footer unmounts", async () => {
    const { root, quota } = await render(); await focus(quota()); await act(async () => root.unmount());
    expect(details()).toBeNull();
  });
  it("renders no footer without an active connection", async () => {
    activeConnection = null; const { container, root } = await render();
    expect(container.querySelector(".personal-space")).toBeNull();
    await act(async () => root.unmount());
  });
});

describe("PersonalSpaceCard sandbox notice", () => {
  beforeEach(() => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    vi.stubGlobal("ResizeObserver", class { observe() {} unobserve() {} disconnect() {} });
    activeConnection = { id: "local", label: "Local", kind: ClientConnectionKind.Local };
  });
  afterEach(() => { document.body.innerHTML = ""; });

  it("states a Host with no system sandbox and the preparation command", async () => {
    sectionQueryState = { isPending: false, isError: false, data: { ...accountUsage(), diagnostics: { messages: [], sandbox: { state: "degraded", command: "./scripts/install.sh --prepare-system", requires_sudo: true } } } };
    const { container, root } = await render();
    const notice = container.querySelector('[role="note"]');
    expect(notice?.textContent).toContain(t("shell.sandboxNotice.noSystemSandbox"));
    expect(notice?.querySelector("code")?.textContent).toBe("./scripts/install.sh --prepare-system");
    await act(async () => root.unmount());
  });
  it("shows nothing for a sandboxed Host", async () => {
    sectionQueryState = { isPending: false, isError: false, data: { ...accountUsage(), diagnostics: { messages: [], sandbox: { state: "available", command: null, requires_sudo: false } } } };
    const { container, root } = await render();
    expect(container.querySelector('[role="note"]')).toBeNull();
    await act(async () => root.unmount());
  });
});
