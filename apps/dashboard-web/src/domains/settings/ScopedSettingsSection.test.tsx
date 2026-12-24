// @vitest-environment jsdom
import { act, StrictMode } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { ScopedSettingsPatch } from "@/generated/ui/schemas";
import { Locale, setLocale } from "@/infra/i18n/locale";
import { t } from "@/infra/i18n/t";
import type { LocalizedSettingsDocument, LocalizedSettingsField } from "./settingsPresentation";
import { ScopedSettingsSection } from "./ScopedSettingsSection";
import type { ScopedSettingsTarget } from "./scopedSettingsTarget";

const notices = vi.hoisted(() => ({ pushFailureNotice: vi.fn() }));
vi.mock("@/app/noticeStore", () => ({ useNoticeStore: () => notices }));

const notificationSettings = vi.hoisted(() => ({
  calls: [] as string[],
  host: "web-browser" as "web-browser" | "desktop-app" | "mobile-app",
  canOpen: false,
  permissionFailure: false,
  open: null as null | ((host: string) => Promise<{ outcome: "opened" | "unsupported" | "failed" }>),
}));
vi.mock("@/app/env", () => ({ readConfiguredClientHost: () => notificationSettings.host }));
vi.mock("@/infra/notifications/platformInteractionNotifications", async () => {
  const actual = await vi.importActual<typeof import("@/infra/notifications/platformInteractionNotifications")>(
    "@/infra/notifications/platformInteractionNotifications",
  );
  return {
    ...actual,
    readInteractionNotificationSettingsAvailability: async () => notificationSettings.canOpen,
    readInteractionPopupPermission: async (host: "web-browser" | "desktop-app" | "mobile-app") => {
      if (notificationSettings.permissionFailure) throw new Error("permission API unavailable");
      return host === "desktop-app"
        ? globalThis.Notification.permission === "granted" ? "granted" : "denied"
        : actual.readInteractionPopupPermission(host);
    },
    openInteractionNotificationSettings: async (host: "web-browser" | "desktop-app" | "mobile-app") => {
      notificationSettings.calls.push(host);
      return notificationSettings.open === null
        ? actual.openInteractionNotificationSettings(host)
        : notificationSettings.open(host);
    },
  };
});

// The locale/timezone controls render through the shared `Select` primitive,
// which positions its popover through floating-ui (observes element size) and
// scrolls the active option into view on open — jsdom implements neither, so
// both are stubbed here the same way primitives/Select.test.tsx stubs them.
class TestResizeObserver implements ResizeObserver {
  observe() {}
  unobserve() {}
  disconnect() {}
}

// A field nobody has set at this scope still has a value: the one that applies.
// Showing it as the control's placeholder says both things at once — nothing was
// set here, and this is what runs — where "Unset" said only the first, and a
// number control that fell back to zero said something false.
function field(overrides: Partial<LocalizedSettingsField>): LocalizedSettingsField {
  return {
    key: "execution.seed",
    section: "execution",
    title: "Random seed",
    description: "Seed",
    control_kind: "number",
    editable: true,
    secret: false,
    supported_scopes: ["instance", "context"],
    metadata: null,
    local_value: null,
    effective_value: 42,
    inherited_from: "builtin",
    ...overrides,
  } as LocalizedSettingsField;
}

function documentOf(
  fields: readonly LocalizedSettingsField[],
  target: ScopedSettingsTarget,
): LocalizedSettingsDocument {
  return {
    scope: target.scope,
    context_id: target.scope === "instance" ? null : target.contextId,
    inference_id: target.scope === "context" ? target.inferenceId : null,
    surfaces: [],
    fields: [...fields],
  };
}

async function renderSection(
  fields: readonly LocalizedSettingsField[],
  target: ScopedSettingsTarget = { scope: "context", contextId: "context-1", inferenceId: null },
  groupTitle?: string,
  strict = false,
  onSave = vi.fn(async () => undefined),
) {
  const container = document.createElement("div");
  document.body.appendChild(container);
  const root = createRoot(container);
  await act(async () => {
    const section = (
      <ScopedSettingsSection
        document={documentOf(fields, target)}
        groupTitle={groupTitle}
        fieldKeys={fields.map((entry) => entry.key)}
        onSave={onSave}
        readOnly={false}
        saveLabel="Execution"
        target={target}
      />
    );
    root.render(strict ? <StrictMode>{section}</StrictMode> : section);
  });
  return { container, root };
}

describe("Scoped settings controls", () => {
  it("shows only authorization before grant, then both preferences, and rechecks revoked permission", async () => {
    let permission: NotificationPermission = "default";
    const requestPermission = vi.fn(async (): Promise<NotificationPermission> => { permission = "granted"; return permission; });
    vi.stubGlobal("Notification", { get permission() { return permission; }, requestPermission });
    const onSave = vi.fn(async () => undefined);
    const { container, root } = await renderSection([
      field({ key: "notifications.interaction_sound_enabled", title: "Sound", control_kind: "boolean", local_value: false, effective_value: false }),
      field({ key: "notifications.interaction_popup_enabled", title: "Popups", control_kind: "boolean", local_value: false, effective_value: false }),
    ], { scope: "instance" }, undefined, false, onSave);
    try {
      expect(container.querySelectorAll('[role="switch"]').length).toBe(0);
      expect(container.querySelector("[role=status]")).toBeNull();
      expect(container.querySelector("button")?.textContent).toBe(t("settings.notificationCapability.authorize"));
      expect(requestPermission).toHaveBeenCalledTimes(0);
      await act(async () => container.querySelector<HTMLButtonElement>("button")?.click());
      expect(requestPermission).toHaveBeenCalledTimes(1);
      expect(container.querySelectorAll('[role="switch"]').length).toBe(2);
      const popup = container.querySelectorAll<HTMLInputElement>('[role="switch"]')[1];
      await act(async () => popup?.click());
      expect(popup?.checked).toBe(true);
      expect(onSave).toHaveBeenCalledTimes(1);
      permission = "denied";
      await act(async () => window.dispatchEvent(new Event("focus")));
      expect(container.querySelectorAll('[role="switch"]').length).toBe(0);
      expect(container.textContent).toContain(t("settings.notificationCapability.recovery.browser"));
      expect(requestPermission).toHaveBeenCalledTimes(1);
      permission = "granted";
      await act(async () => container.querySelector<HTMLButtonElement>("button")?.click());
      expect(container.querySelectorAll('[role="switch"]').length).toBe(2);
      expect(container.querySelectorAll<HTMLInputElement>('[role="switch"]')[1]?.checked).toBe(true);
      expect(onSave).toHaveBeenCalledTimes(1);
      expect(requestPermission).toHaveBeenCalledTimes(1);
    } finally {
      await act(async () => root.unmount());
      vi.unstubAllGlobals();
    }
  });
  it("refuses a popup preference edit when permission was revoked since the last check", async () => {
    let permission: NotificationPermission = "granted";
    const requestPermission = vi.fn(async () => permission);
    vi.stubGlobal("Notification", { get permission() { return permission; }, requestPermission });
    const onSave = vi.fn(async () => undefined);
    const { container, root } = await renderSection([
      field({ key: "notifications.interaction_popup_enabled", control_kind: "boolean", local_value: false, effective_value: false }),
    ], { scope: "instance" }, undefined, false, onSave);
    try {
      expect(container.querySelector<HTMLInputElement>('[role="switch"]')?.disabled).toBe(false);
      permission = "denied";
      await act(async () => container.querySelector<HTMLInputElement>('[role="switch"]')?.click());
      expect(container.querySelectorAll('[role="switch"]').length).toBe(0);
      expect(container.textContent).toContain(t("settings.notificationCapability.recovery.browser"));
      expect(onSave).toHaveBeenCalledTimes(0);
      expect(requestPermission).toHaveBeenCalledTimes(0);
    } finally {
      await act(async () => root.unmount());
      vi.unstubAllGlobals();
    }
  });
  it("waits for actual grant and leaves preferences hidden after a dismissed request", async () => {
    let resolveRequest: (permission: NotificationPermission) => void = () => undefined;
    const requestPermission = vi.fn(() => new Promise<NotificationPermission>((resolve) => { resolveRequest = resolve; }));
    vi.stubGlobal("Notification", { permission: "default", requestPermission });
    const onSave = vi.fn(async () => undefined);
    const { container, root } = await renderSection([
      field({ key: "notifications.interaction_popup_enabled", control_kind: "boolean", local_value: true, effective_value: true }),
    ], { scope: "instance" }, undefined, false, onSave);
    try {
      await act(async () => container.querySelector<HTMLButtonElement>("button")?.click());
      expect(container.querySelector<HTMLButtonElement>("button")?.disabled).toBe(true);
      expect(container.querySelectorAll('[role="switch"]').length).toBe(0);
      await act(async () => resolveRequest("default"));
      expect(container.querySelector<HTMLButtonElement>("button")?.disabled).toBe(false);
      expect(container.querySelector("[role=status]")).toBeNull();
      expect(container.querySelector("button")?.textContent).toBe(t("settings.notificationCapability.authorize"));
      expect(container.querySelectorAll('[role="switch"]').length).toBe(0);
      expect(onSave).toHaveBeenCalledTimes(0);
    } finally {
      await act(async () => root.unmount());
      vi.unstubAllGlobals();
    }
  });
  it("keeps both preferences hidden after denial and recovers without prompting or saving", async () => {
    let permission: NotificationPermission = "default";
    const requestPermission = vi.fn(async (): Promise<NotificationPermission> => { permission = "denied"; return permission; });
    vi.stubGlobal("Notification", { get permission() { return permission; }, requestPermission });
    const onSave = vi.fn(async () => undefined);
    const { container, root } = await renderSection([
      field({ key: "notifications.interaction_sound_enabled", control_kind: "boolean", local_value: true, effective_value: true }),
      field({ key: "notifications.interaction_popup_enabled", control_kind: "boolean", local_value: true, effective_value: true }),
    ], { scope: "instance" }, undefined, false, onSave);
    try {
      await act(async () => container.querySelector<HTMLButtonElement>("button")?.click());
      expect(container.querySelectorAll('[role="switch"]').length).toBe(0);
      expect(container.textContent).toContain(t("settings.notificationCapability.recovery.browser"));
      permission = "granted";
      await act(async () => container.querySelector<HTMLButtonElement>("button")?.click());
      expect(container.querySelectorAll<HTMLInputElement>('[role="switch"]')).toHaveLength(2);
      expect(Array.from(container.querySelectorAll<HTMLInputElement>('[role="switch"]')).every((toggle) => toggle.checked)).toBe(true);
      expect(requestPermission).toHaveBeenCalledTimes(1);
      expect(onSave).toHaveBeenCalledTimes(0);
    } finally {
      await act(async () => root.unmount());
      vi.unstubAllGlobals();
    }
  });
  it("keeps preferences hidden when authorization fails and offers recovery", async () => {
    const requestPermission = vi.fn(async () => { throw new Error("Permission service unavailable"); });
    vi.stubGlobal("Notification", { permission: "default", requestPermission });
    const onSave = vi.fn(async () => undefined);
    const { container, root } = await renderSection([
      field({ key: "notifications.interaction_popup_enabled", control_kind: "boolean", local_value: true, effective_value: true }),
    ], { scope: "instance" }, undefined, false, onSave);
    try {
      await act(async () => container.querySelector<HTMLButtonElement>("button")?.click());
      expect(container.querySelectorAll('[role="switch"]').length).toBe(0);
      expect(container.textContent).toContain("HTTPS or localhost");
      expect(onSave).toHaveBeenCalledTimes(0);
    } finally {
      await act(async () => root.unmount());
      vi.unstubAllGlobals();
    }
  });
  it("shows an inherited true popup preference as on, matching the checked control", async () => {
    vi.stubGlobal("Notification", { permission: "granted", requestPermission: vi.fn() });
    const { container, root } = await renderSection([
      field({
        key: "notifications.interaction_popup_enabled",
        title: "System notification",
        control_kind: "boolean",
        local_value: null,
        effective_value: true,
        inherited_from: "builtin",
      }),
    ], { scope: "instance" });
    try {
      const popup = container.querySelector<HTMLInputElement>('[role="switch"]');
      expect(popup?.checked).toBe(true);
    } finally {
      await act(async () => root.unmount());
      vi.unstubAllGlobals();
    }
  });
  it("shows an explicit or inherited false popup preference as off, matching the unchecked control", async () => {
    vi.stubGlobal("Notification", { permission: "granted", requestPermission: vi.fn() });
    const target = { scope: "instance" as const };
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);
    async function render(local: boolean | null, effective: boolean) {
      const popup = field({
        key: "notifications.interaction_popup_enabled",
        title: "System notification",
        control_kind: "boolean",
        local_value: local,
        effective_value: effective,
        inherited_from: local === null ? "builtin" : "instance",
      });
      await act(async () => {
        root.render(
          <ScopedSettingsSection
            document={documentOf([popup], target)}
            fieldKeys={[popup.key]}
            onSave={async () => undefined}
            readOnly={false}
            saveLabel="Notifications"
            target={target}
          />,
        );
      });
    }
    try {
      await render(false, false);
      expect(container.querySelector<HTMLInputElement>('[role="switch"]')?.checked).toBe(false);
      await render(null, false);
      expect(container.querySelector<HTMLInputElement>('[role="switch"]')?.checked).toBe(false);
    } finally {
      await act(async () => root.unmount());
      vi.unstubAllGlobals();
    }
  });
  it("follows an unsaved popup edit and the reloaded document", async () => {
    vi.stubGlobal("Notification", { permission: "granted", requestPermission: vi.fn() });
    const onSave = vi.fn(async (patch: ScopedSettingsPatch) => {
      void patch;
    });
    const target = { scope: "instance" as const };
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);
    function popup(local: boolean | null, effective: boolean) {
      return field({
        key: "notifications.interaction_popup_enabled",
        title: "System notification",
        control_kind: "boolean",
        local_value: local,
        effective_value: effective,
        inherited_from: local === null ? "builtin" : "instance",
      });
    }
    async function render(local: boolean | null, effective: boolean) {
      const next = popup(local, effective);
      await act(async () => {
        root.render(
          <ScopedSettingsSection
            document={documentOf([next], target)}
            fieldKeys={[next.key]}
            onSave={onSave}
            readOnly={false}
            saveLabel="Notifications"
            target={target}
          />,
        );
      });
    }
    try {
      await render(null, true);
      const toggle = () => container.querySelector<HTMLInputElement>('[role="switch"]');
      expect(toggle()?.checked).toBe(true);
      await act(async () => toggle()?.click());
      expect(toggle()?.checked).toBe(false);
      expect(onSave).toHaveBeenCalledTimes(1);
      expect(onSave.mock.calls[0]?.[0]).toMatchObject({ notifications: { interaction_popup_enabled: false } });
      await render(false, false);
      expect(toggle()?.checked).toBe(false);
      await render(null, true);
      expect(toggle()?.checked).toBe(true);
      expect(onSave).toHaveBeenCalledTimes(1);
    } finally {
      await act(async () => root.unmount());
      vi.unstubAllGlobals();
    }
  });
  it("offers browser guidance and recheck without pretending to open system settings", async () => {
    let permission: NotificationPermission = "denied";
    vi.stubGlobal("Notification", { get permission() { return permission; }, requestPermission: vi.fn() });
    vi.stubGlobal("navigator", { platform: "Win32", userAgent: "Chrome/130", maxTouchPoints: 0 });
    const onSave = vi.fn(async () => undefined);
    const { container, root } = await renderSection([
      field({ key: "notifications.interaction_popup_enabled", control_kind: "boolean", local_value: true, effective_value: true }),
    ], { scope: "instance" }, undefined, false, onSave);
    try {
      expect([...container.querySelectorAll("button")].some((button) => button.textContent === t("settings.notificationCapability.openSettings"))).toBe(false);
      expect(container.textContent).toContain(t("settings.notificationCapability.recovery.browser"));
      permission = "granted";
      await act(async () => container.querySelector<HTMLButtonElement>("button")?.click());
      expect(container.querySelector<HTMLInputElement>('[role="switch"]')?.checked).toBe(true);
      expect(notificationSettings.calls).toEqual([]);
      expect(onSave).not.toHaveBeenCalled();
    } finally {
      await act(async () => root.unmount());
      vi.unstubAllGlobals();
    }
  });
  it("shows one state per permission and visibly answers a recheck of a blocked permission", async () => {
    let permission: NotificationPermission = "denied";
    vi.stubGlobal("Notification", { get permission() { return permission; }, requestPermission: vi.fn() });
    const { container, root } = await renderSection([
      field({ key: "notifications.interaction_popup_enabled", control_kind: "boolean", local_value: true, effective_value: true }),
    ], { scope: "instance" }, undefined, false, vi.fn(async () => undefined));
    try {
      const recheck = () => [...container.querySelectorAll("button")].find((button) => button.textContent === t("settings.notificationCapability.recheck"));
      expect(container.querySelectorAll("[role=status]").length).toBe(1);
      expect(container.textContent).not.toContain(t("settings.notificationCapability.stillBlocked"));
      await act(async () => recheck()?.click());
      expect(container.textContent).toContain(t("settings.notificationCapability.stillBlocked"));
      permission = "granted";
      await act(async () => recheck()?.click());
      expect(container.querySelectorAll('[role="switch"]').length).toBe(1);
      expect(container.querySelector("[role=status]")).toBeNull();
      expect(recheck()).toBeUndefined();
    } finally {
      await act(async () => root.unmount());
      vi.unstubAllGlobals();
    }
  });
  it("retains the native settings recovery action when reading notification permission fails", async () => {
    notificationSettings.host = "desktop-app";
    notificationSettings.canOpen = true;
    notificationSettings.permissionFailure = true;
    notificationSettings.open = async () => ({ outcome: "opened" });
    vi.stubGlobal("navigator", { platform: "MacIntel", userAgent: "Safari", maxTouchPoints: 0 });
    const onSave = vi.fn(async () => undefined);
    const { container, root } = await renderSection([
      field({ key: "notifications.interaction_popup_enabled", control_kind: "boolean", local_value: true, effective_value: true }),
    ], { scope: "instance" }, undefined, false, onSave);
    try {
      const open = [...container.querySelectorAll("button")].find((button) => button.textContent === t("settings.notificationCapability.openSettings"));
      expect(open).toBeDefined();
      await act(async () => open?.click());
      expect(notificationSettings.calls).toEqual(["desktop-app"]);
      expect(container.textContent).toContain(t("settings.notificationCapability.recovery.macos"));
      expect(container.textContent).toContain(t("settings.notificationCapability.openSettingsOpened"));
      expect(onSave).not.toHaveBeenCalled();
    } finally {
      await act(async () => root.unmount());
      vi.unstubAllGlobals();
    }
  });
  it("reports a notification settings launch failure without changing the shared preference", async () => {
    notificationSettings.host = "desktop-app";
    notificationSettings.canOpen = true;
    vi.stubGlobal("Notification", { permission: "granted", requestPermission: vi.fn() });
    vi.stubGlobal("navigator", { platform: "MacIntel", userAgent: "Safari", maxTouchPoints: 0 });
    let resolveOpen: (result: { outcome: "failed" }) => void = () => undefined;
    notificationSettings.open = () => new Promise((resolve) => { resolveOpen = resolve; });
    const onSave = vi.fn(async () => undefined);
    const { container, root } = await renderSection([
      field({ key: "notifications.interaction_popup_enabled", control_kind: "boolean", local_value: null, effective_value: true, inherited_from: "builtin" }),
    ], { scope: "instance" }, undefined, false, onSave);
    try {
      const open = [...container.querySelectorAll("button")].find((button) => button.textContent === t("settings.notificationCapability.openSettings"));
      await act(async () => open?.click());
      expect(open?.disabled).toBe(true);
      expect(open?.getAttribute("aria-busy")).toBe("true");
      expect(container.querySelector<HTMLInputElement>('[role="switch"]')?.checked).toBe(true);
      expect(onSave).toHaveBeenCalledTimes(0);
      await act(async () => resolveOpen({ outcome: "failed" }));
      expect(open?.disabled).toBe(false);
      expect(container.textContent).toContain(t("settings.notificationCapability.openSettingsFailed"));
      expect(container.textContent).toContain(t("settings.notificationCapability.recovery.macos"));
      expect(container.querySelector<HTMLInputElement>('[role="switch"]')?.checked).toBe(true);
      expect(onSave).toHaveBeenCalledTimes(0);
    } finally {
      await act(async () => root.unmount());
      vi.unstubAllGlobals();
    }
  });
  it("rechecks permission after notification settings open", async () => {
    notificationSettings.host = "desktop-app";
    notificationSettings.canOpen = true;
    let permission: NotificationPermission = "granted";
    vi.stubGlobal("Notification", { get permission() { return permission; }, requestPermission: vi.fn(async () => permission) });
    vi.stubGlobal("navigator", { platform: "MacIntel", userAgent: "Safari", maxTouchPoints: 0 });
    notificationSettings.open = vi.fn(async () => ({ outcome: "opened" as const }));
    const onSave = vi.fn(async () => undefined);
    const { container, root } = await renderSection([
      field({ key: "notifications.interaction_popup_enabled", control_kind: "boolean", local_value: false, effective_value: false }),
    ], { scope: "instance" }, undefined, false, onSave);
    try {
      const open = [...container.querySelectorAll("button")].find((button) => button.textContent === t("settings.notificationCapability.openSettings"));
      await act(async () => open?.click());
      expect(notificationSettings.open).toHaveBeenCalledWith("desktop-app");
      expect(container.textContent).toContain(t("settings.notificationCapability.openSettingsOpened"));
      expect(container.querySelector<HTMLInputElement>('[role="switch"]')?.checked).toBe(false);
      expect(onSave).toHaveBeenCalledTimes(0);
      permission = "denied";
      await act(async () => window.dispatchEvent(new Event("focus")));
      expect(container.querySelectorAll('[role="switch"]').length).toBe(0);
      expect([...container.querySelectorAll("button")].some((button) => button.textContent === t("settings.notificationCapability.authorize"))).toBe(true);
      expect(container.textContent).toContain(t("settings.notificationCapability.recovery.macos"));
      expect(onSave).toHaveBeenCalledTimes(0);
    } finally {
      await act(async () => root.unmount());
      vi.unstubAllGlobals();
    }
  });
  it("offers recovery when notification API is unavailable without changing settings", async () => {
    const descriptor = Object.getOwnPropertyDescriptor(globalThis, "Notification");
    Reflect.deleteProperty(globalThis, "Notification");
    const onSave = vi.fn(async () => undefined);
    const { container, root } = await renderSection([
      field({ key: "notifications.interaction_popup_enabled", control_kind: "boolean", local_value: true, effective_value: true }),
    ], { scope: "instance" }, undefined, false, onSave);
    try {
      expect(container.querySelectorAll('[role="switch"]').length).toBe(0);
      expect(container.textContent).toContain("HTTPS or localhost");
      expect(container.querySelector<HTMLButtonElement>("button")?.textContent).toBe(t("settings.notificationCapability.recheck"));
      expect(onSave).toHaveBeenCalledTimes(0);
    } finally {
      await act(async () => root.unmount());
      if (descriptor !== undefined) Object.defineProperty(globalThis, "Notification", descriptor);
    }
  });
  it("owns a sound preview only after enabling sound and releases it on StrictMode unmount", async () => {
    const close = vi.fn(async () => undefined);
    const acquire = vi.fn(function AudioContextCtor() {
      return {
        state: "running", currentTime: 0, destination: {}, close,
        resume: async () => undefined,
        createOscillator: () => ({ frequency: { setValueAtTime() {} }, connect() {}, start() {}, stop() {} }),
        createGain: () => ({ gain: { setValueAtTime() {}, exponentialRampToValueAtTime() {} }, connect() {} }),
      };
    });
    vi.stubGlobal("AudioContext", acquire);
    vi.stubGlobal("Notification", { permission: "granted" });
    const { container, root } = await renderSection([
      field({ key: "notifications.interaction_sound_enabled", control_kind: "boolean", local_value: false, effective_value: false }),
    ], { scope: "instance" }, undefined, true);
    try {
      window.dispatchEvent(new Event("pointerdown"));
      expect(acquire).toHaveBeenCalledTimes(0);
      await act(async () => container.querySelector<HTMLButtonElement>('[role="switch"]')?.click());
      expect(acquire).toHaveBeenCalledTimes(1);
      expect(close).toHaveBeenCalledTimes(0);
    } finally {
      await act(async () => root.unmount());
      vi.unstubAllGlobals();
    }
    expect(close).toHaveBeenCalledTimes(1);
  });
  it("does not acquire sound resources for unrelated settings or after their owners unmount", async () => {
    const acquire = vi.fn(function AudioContextCtor() { return { resume: async () => undefined }; });
    vi.stubGlobal("AudioContext", acquire);
    try {
      for (let index = 0; index < 12; index += 1) {
        const { root } = await renderSection([field({})]);
        await act(async () => root.unmount());
      }
      window.dispatchEvent(new Event("pointerdown"));
      window.dispatchEvent(new Event("keydown"));
      await Promise.resolve();
      expect(acquire).toHaveBeenCalledTimes(0);
      const { root } = await renderSection([field({})]);
      try {
        window.dispatchEvent(new Event("pointerdown"));
        expect(acquire).toHaveBeenCalledTimes(0);
      } finally { await act(async () => root.unmount()); }
    } finally { vi.unstubAllGlobals(); }
  });
  it.each(["number", "boolean", "timezone"])("associates a %s control with its visible setting title and description", async (control_kind) => {
    const { container, root } = await renderSection([field({ control_kind, title: "Visible setting", description: "Visible description" } as Partial<LocalizedSettingsField>)]);
    try {
      const control = container.querySelector<HTMLElement>('input, [aria-haspopup="listbox"], [role="radiogroup"]');
      const title = document.getElementById(control?.getAttribute("aria-labelledby") ?? "");
      const description = document.getElementById(control?.getAttribute("aria-describedby") ?? "");
      expect(title?.textContent).toBe("Visible setting");
      expect(description?.textContent).toBe("Visible description");
    } finally { await act(async () => root.unmount()); }
  });
  beforeEach(() => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    globalThis.ResizeObserver = TestResizeObserver;
    Element.prototype.scrollIntoView = vi.fn();
    notificationSettings.calls.length = 0;
    notificationSettings.open = null;
    notificationSettings.host = "web-browser";
    notificationSettings.canOpen = false;
    notificationSettings.permissionFailure = false;
  });

  afterEach(() => {
    document.body.innerHTML = "";
  });

  it("shows the inherited value as placeholder on a number nobody set here", async () => {
    const { container, root } = await renderSection([field({})]);

    const input = container.querySelector<HTMLInputElement>('input[type="number"]');
    expect(input).not.toBeNull();
    // Empty, not zero: this scope holds no value, and zero is a value.
    expect(input?.value).toBe("");
    expect(input?.placeholder ?? "").toContain("42");

    await act(async () => root.unmount());
  });

  it("shows this scope's own value once it has one", async () => {
    const { container, root } = await renderSection([
      field({ local_value: 7, effective_value: 7, inherited_from: "context" }),
    ]);

    const input = container.querySelector<HTMLInputElement>('input[type="number"]');
    expect(input?.value).toBe("7");

    await act(async () => root.unmount());
  });

  it("never labels a field unset while a value applies to it", async () => {
    const { container, root } = await renderSection([
      field({}),
      field({
        key: "execution.code_context_keep_steps",
        title: "Kept code steps",
        effective_value: 0,
      }),
    ]);

    const placeholders = [
      ...container.querySelectorAll<HTMLInputElement>('input[type="number"]'),
    ].map((input) => input.placeholder);
    expect(placeholders).toHaveLength(2);
    // Including the one whose value is zero: it applies, so it is shown.
    expect(placeholders.some((text) => text.includes("0"))).toBe(true);
    expect(placeholders.filter((text) => text.includes("Unset"))).toEqual([]);
    expect(container.textContent ?? "").not.toContain("Unset");

    await act(async () => root.unmount());
  });

  it("shows a Run's builtin timezone instead of an unset label", async () => {
    const { container, root } = await renderSection(
      [
        field({
          key: "profile.user_timezone",
          section: "profile",
          title: "User timezone",
          control_kind: "timezone",
          effective_value: "Asia/Shanghai",
          inherited_from: "builtin",
          local_value: null,
        }),
      ],
      { scope: "context", contextId: "context-1", inferenceId: "run-1" },
    );

    const trigger = container.querySelector('[aria-haspopup="listbox"]');
    expect(trigger?.textContent).toBe("Asia/Shanghai (default)");
    expect(container.textContent ?? "").not.toContain("Unset");

    await act(async () => root.unmount());
  });

});

it("uses only each field's restart metadata to disclose restart requirements", async () => {
  const { container, root } = await renderSection([
    field({ metadata: { restart_required: true } }),
    field({ key: "execution.temperature", metadata: { restart_required: false } }),
  ]);
  expect(container.querySelectorAll('[role="note"]')).toHaveLength(1);
  expect(container.querySelector('[role="note"]')?.closest(".setting-row")?.textContent).toContain("Random seed");
  await act(async () => root.unmount());
});

it("keeps one metadata-backed restart note with the affected group heading", async () => {
  const { container, root } = await renderSection([
    field({ metadata: { restart_required: true } }),
    field({ key: "execution.temperature", metadata: { restart_required: true } }),
  ], { scope: "instance" }, "Diagnostic capture");
  expect(container.querySelectorAll('[role="note"]')).toHaveLength(1);
  expect(container.querySelector('[role="note"]')?.closest(".settings-group-head")?.querySelector("h2")?.textContent).toBe("Diagnostic capture");
  expect(container.querySelectorAll('.setting-row [role="note"]')).toHaveLength(0);
  await act(async () => root.unmount());
});

it("puts each field's description behind a help mark and draws none without one", async () => {
  const { container, root } = await renderSection([
    field({ description: "Seed the sampler" }),
    field({ key: "execution.temperature", title: "Temperature", description: "" }),
  ]);
  const rows = [...container.querySelectorAll(".setting-row")];
  expect(rows.map((row) => row.querySelectorAll(".setting-row-help").length)).toEqual([1, 0]);
  expect(rows[0]?.querySelector(".setting-row-help")?.getAttribute("data-tooltip")).toBe("Seed the sampler");
  await act(async () => root.unmount());
});

it("labels the retry sub-controls in the reader's locale", async () => {
  const retry = field({ key: "execution.retry", title: "Retry policy", control_kind: "retry", effective_value: { max_attempts: 3, wait_min: 1, wait_max: 60, wait_multiplier: 2 }, inherited_from: "builtin" });
  async function labels(locale: Locale): Promise<string[]> {
    setLocale(locale);
    const { container, root } = await renderSection([retry]);
    const rendered = [...container.querySelectorAll(".setting-row-label strong")].map((label) => label.textContent ?? "");
    await act(async () => root.unmount());
    return rendered;
  }
  try {
    const english = await labels(Locale.EN);
    const chinese = await labels(Locale.ZH_CN);
    expect(english).toHaveLength(4);
    expect(chinese).toHaveLength(4);
    expect(chinese.filter((label, index) => label === english[index])).toEqual([]);
  } finally {
    setLocale(Locale.EN);
  }
});

it("indents a dependent field and disables it until the field it depends on is on", async () => {
  const instance: ScopedSettingsTarget = { scope: "instance" };
  const diagnostics = [
    field({ key: "diagnostics.trace_enabled", title: "Trace capture", control_kind: "boolean", supported_scopes: ["instance"], effective_value: false, depends_on: null }),
    field({ key: "diagnostics.retention_max_diagnostics", title: "Retained diagnostics", control_kind: "number", supported_scopes: ["instance"], effective_value: 500, depends_on: "diagnostics.trace_enabled" }),
    field({ key: "diagnostics.evaluation_preset", title: "Evaluation capture", control_kind: "boolean", supported_scopes: ["instance"], effective_value: false, depends_on: "diagnostics.trace_enabled" }),
  ];
  const { container, root } = await renderSection(diagnostics, instance);
  const rows = [...container.querySelectorAll<HTMLElement>(".setting-row--field")];
  expect(rows.map((row) => row.classList.contains("is-dependent"))).toEqual([false, true, true]);
  const controls = () => rows.map((row) => row.querySelector<HTMLInputElement>(".setting-control input"));
  expect(controls().map((control) => control?.getAttribute("role"))).toEqual(["switch", null, "switch"]);
  expect(controls().map((control) => control?.disabled)).toEqual([false, true, true]);
  await act(async () => controls()[0]?.click());
  expect(controls().map((control) => control?.disabled)).toEqual([false, false, false]);
  await act(async () => root.unmount());
});
