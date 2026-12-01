// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { InteractionNotificationCoordinator, InteractionPopupUnavailableError, type InteractionSoundPort } from "./interactionNotifications";

const isPermissionGranted = vi.fn<() => Promise<boolean>>();
const requestPermission = vi.fn<() => Promise<NotificationPermission>>();
const sendNotification = vi.fn();
const invoke = vi.hoisted(() => vi.fn());

vi.mock("@tauri-apps/plugin-notification", () => ({
  isPermissionGranted: (...args: []) => isPermissionGranted(...args),
  requestPermission: (...args: []) => requestPermission(...args),
  sendNotification: (...args: [unknown]) => sendNotification(...args),
}));
vi.mock("@tauri-apps/api/core", () => ({
  invoke: (...args: unknown[]) => invoke(...args),
}));

const { createInteractionPopupPort, createInteractionSoundPort, interactionPopupRecoveryGuide, readInteractionNotificationSettingsAvailability, openInteractionNotificationSettings, requestInteractionPopupPermission } = await import(
  "./platformInteractionNotifications"
);

describe("popup permission recovery", () => {
  afterEach(() => vi.unstubAllGlobals());

  it.each([
    ["desktop-app", "MacIntel", "", "macos"],
    ["desktop-app", "Win32", "", "native"],
    ["desktop-app", "Linux x86_64", "", "native"],
    ["mobile-app", "", "Android", "android"],
    ["mobile-app", "iPhone", "iPhone", "ios"],
    ["mobile-app", "", "", "native"],
    ["web-browser", "MacIntel", "Version/18 Safari/605.1", "safari"],
    ["web-browser", "Win32", "Chrome/130 Safari/537", "browser"],
  ] as const)("offers a local guide for %s on %s", (host, platform, userAgent, guide) => {
    vi.stubGlobal("navigator", { platform, userAgent, maxTouchPoints: 0 });
    expect(interactionPopupRecoveryGuide(host)).toBe(guide);
  });

  it("does not ask a blocked browser for permission again", async () => {
    const requestPermission = vi.fn();
    vi.stubGlobal("Notification", { permission: "denied", requestPermission });
    expect(await requestInteractionPopupPermission("web-browser")).toBe("denied");
    expect(requestPermission).toHaveBeenCalledTimes(0);
  });

  it.each(["prompt", "denied", "unavailable"] as const)("classifies browser capability %s without requesting it", async (permission) => {
    const request = vi.fn();
    vi.stubGlobal("Notification", { permission: permission === "prompt" ? "default" : permission, requestPermission: request });
    if (permission === "unavailable") Reflect.deleteProperty(globalThis, "Notification");
    const failure = await createInteractionPopupPort("web-browser").send("Review", "Confirm", false).catch((error: unknown) => error);
    expect(failure).toBeInstanceOf(InteractionPopupUnavailableError);
    expect(failure).toMatchObject({ permission });
    expect(request).toHaveBeenCalledTimes(0);
  });

  it.each(["web-browser", "desktop-app", "mobile-app"] as const)("reports revoked permission per arrival batch and resumes new notifications after recovery on %s", async (host) => {
    let permission: NotificationPermission = "granted";
    const delivered: string[] = [];
    const browserRequest = vi.fn();
    class BrowserNotification {
      static get permission() { return permission; }
      static requestPermission = browserRequest;
      constructor(title: string) { delivered.push(title); }
    }
    vi.stubGlobal("Notification", BrowserNotification);
    isPermissionGranted.mockReset().mockImplementation(async () => permission === "granted");
    requestPermission.mockReset();
    sendNotification.mockReset().mockImplementation(({ title }: { title: string }) => { delivered.push(title); });
    const report = vi.fn();
    const sound = vi.fn(async () => undefined);
    const coordinator = new InteractionNotificationCoordinator(createInteractionPopupPort(host), { play: sound, dispose: async () => undefined }, report);
    const arrival = (messageId: string) => ({ connectionId: "host", contextId: "workspace", channelId: "channel", contextTitle: messageId, messageId, body: "Review\nConfirm" });
    const preferences = { popupEnabled: true, soundEnabled: true };
    const first = arrival("before-revocation");
    await coordinator.reconcile([first], preferences);
    expect(delivered).toEqual([first.contextTitle]);

    permission = "denied";
    const second = arrival("revoked-one");
    const third = arrival("revoked-two");
    await coordinator.reconcile([first, second, third], preferences);
    await coordinator.reconcile([first, second, third], preferences);
    expect(report).toHaveBeenCalledTimes(1);
    expect(report.mock.calls[0]?.[1]).toBeInstanceOf(InteractionPopupUnavailableError);
    expect(report.mock.calls[0]?.[1]).toMatchObject({ permission: "denied" });
    expect(delivered).toEqual([first.contextTitle]);
    expect(sound).toHaveBeenCalledTimes(3);

    permission = "granted";
    await coordinator.reconcile([first, second, third], preferences);
    expect(delivered).toEqual([first.contextTitle]);
    const recovered = arrival("after-recovery");
    await coordinator.reconcile([first, second, third, recovered], preferences);
    expect(delivered).toEqual([first.contextTitle, recovered.contextTitle]);

    permission = "denied";
    await coordinator.reconcile([first, second, third, recovered, arrival("second-revocation")], preferences);
    expect(report).toHaveBeenCalledTimes(2);
    expect(browserRequest).toHaveBeenCalledTimes(0);
    expect(requestPermission).toHaveBeenCalledTimes(0);
    expect(preferences).toEqual({ popupEnabled: true, soundEnabled: true });
  });
});

class FakeGainParam {
  setValueAtTime = vi.fn();
  exponentialRampToValueAtTime = vi.fn();
}

class FakeGainNode {
  gain = new FakeGainParam();
  connect = vi.fn();
}

class FakeBufferSourceNode {
  buffer: unknown = null;
  connect = vi.fn();
  start = vi.fn();
}

/** An AudioContext whose `resume()` never actually reaches "running" — the
 * autoplay-policy failure mode this test suite exists to catch. */
class StuckSuspendedAudioContext {
  state: AudioContextState = "suspended";
  currentTime = 0;
  destination = {};
  resume = vi.fn(async () => {
    // Real browsers silently refuse to resume a context outside a user
    // gesture; state intentionally does not change here.
  });
  createBufferSource = vi.fn(() => new FakeBufferSourceNode());
  decodeAudioData = vi.fn(async (_bytes: ArrayBuffer) => ({ duration: 0.3 }));
  createGain = vi.fn(() => new FakeGainNode());
  close = vi.fn(async () => { this.state = "closed"; });
}

/** An AudioContext that unlocks the moment something calls `resume()` —
 * standing in for a real gesture-driven unlock. */
class UnlockableAudioContext {
  state: AudioContextState = "suspended";
  currentTime = 0;
  destination = {};
  resume = vi.fn(async () => {
    this.state = "running";
  });
  createBufferSource = vi.fn(() => new FakeBufferSourceNode());
  decodeAudioData = vi.fn(async (_bytes: ArrayBuffer) => ({ duration: 0.3 }));
  createGain = vi.fn(() => new FakeGainNode());
  close = vi.fn(async () => { this.state = "closed"; });
}

describe("notification settings navigation", () => {
  beforeEach(() => {
    invoke.mockReset();
  });

  afterEach(() => vi.unstubAllGlobals());

  it("keeps a browser on the manual instructions without invoking the shell", async () => {
    vi.stubGlobal("navigator", { platform: "", userAgent: "Android", maxTouchPoints: 0 });
    invoke.mockResolvedValue({ outcome: "opened" });
    expect(await openInteractionNotificationSettings("web-browser")).toEqual({ outcome: "unsupported" });
    expect(invoke).not.toHaveBeenCalled();
  });

  it.each([
    ["iPhone", "iPhone", 0],
    ["", "Android", 0],
    ["MacIntel", "", 2],
    ["", "", 0],
  ] as const)("does not claim a mobile settings launch for %s", async (platform, userAgent, maxTouchPoints) => {
    vi.stubGlobal("navigator", { platform, userAgent, maxTouchPoints });
    invoke.mockResolvedValue({ outcome: "opened" });
    expect(await openInteractionNotificationSettings("mobile-app")).toEqual({ outcome: "unsupported" });
    expect(invoke).not.toHaveBeenCalled();
  });

  it("uses the native capability reply before offering a settings action", async () => {
    invoke.mockResolvedValue(true);
    expect(await readInteractionNotificationSettingsAvailability("desktop-app")).toBe(true);
    expect(invoke).toHaveBeenCalledWith("notification_settings_available");
    invoke.mockResolvedValue({ available: true });
    expect(await readInteractionNotificationSettingsAvailability("desktop-app")).toBe(false);
    invoke.mockRejectedValue(new Error("older shell has no bridge"));
    expect(await readInteractionNotificationSettingsAvailability("desktop-app")).toBe(false);
    invoke.mockClear();
    expect(await readInteractionNotificationSettingsAvailability("web-browser")).toBe(false);
    expect(await readInteractionNotificationSettingsAvailability("mobile-app")).toBe(false);
    expect(invoke).not.toHaveBeenCalled();
  });

  it("opens the packaged macOS notification pane through the fixed command and no caller target", async () => {
    vi.stubGlobal("navigator", { platform: "MacIntel", userAgent: "Safari", maxTouchPoints: 0 });
    invoke.mockResolvedValue({ outcome: "opened" });
    expect(await openInteractionNotificationSettings("desktop-app")).toEqual({ outcome: "opened" });
    expect(invoke).toHaveBeenCalledTimes(1);
    expect(invoke).toHaveBeenCalledWith("open_app_notification_settings");
  });

  it("lets the desktop shell decide and reports an unsupported result", async () => {
    vi.stubGlobal("navigator", { platform: "MacIntel", userAgent: "", maxTouchPoints: 0 });
    invoke.mockResolvedValue({ outcome: "unsupported" });
    expect(await openInteractionNotificationSettings("desktop-app")).toEqual({ outcome: "unsupported" });
    expect(invoke).toHaveBeenCalledWith("open_app_notification_settings");
  });

  it("reports a shell launch failure without inventing success", async () => {
    vi.stubGlobal("navigator", { platform: "MacIntel", userAgent: "", maxTouchPoints: 0 });
    invoke.mockRejectedValue(new Error("ipc unavailable"));
    expect(await openInteractionNotificationSettings("desktop-app")).toEqual({ outcome: "failed" });
    invoke.mockResolvedValue({ opened: true });
    expect(await openInteractionNotificationSettings("desktop-app")).toEqual({ outcome: "failed" });
  });
});

describe("createInteractionPopupPort (desktop-app / mobile-app host)", () => {
  beforeEach(() => {
    isPermissionGranted.mockReset();
    requestPermission.mockReset();
    sendNotification.mockReset();
  });

  it("checks permission before sending instead of assuming it is granted", async () => {
    isPermissionGranted.mockResolvedValue(false);
    requestPermission.mockResolvedValue("denied");
    const port = createInteractionPopupPort("desktop-app");

    await expect(port.send("Release automation", "Publish package", false)).rejects.toThrow(
      /permission/i,
    );

    expect(isPermissionGranted).toHaveBeenCalledTimes(1);
    expect(requestPermission).toHaveBeenCalledTimes(0);
    expect(sendNotification).not.toHaveBeenCalled();
  });

  it("requests permission through the explicit authorization action and sends after grant", async () => {
    isPermissionGranted.mockResolvedValue(false);
    requestPermission.mockResolvedValue("granted");
    const port = createInteractionPopupPort("desktop-app");

    expect(await requestInteractionPopupPermission("desktop-app")).toBe("granted");
    isPermissionGranted.mockResolvedValue(true);
    await port.send("Release automation", "Publish package", false);

    expect(requestPermission).toHaveBeenCalledTimes(1);
    expect(sendNotification).toHaveBeenCalledWith({
      title: "Release automation",
      body: "Publish package",
    });
  });

  it.each([["MacIntel", true], ["Linux x86_64", true], ["Win32", true], ["", false]] as const)("a desktop notification on %s carries the sound when the platform has one", async (platform, carries) => {
    vi.stubGlobal("navigator", { platform, userAgent: "", maxTouchPoints: 0 });
    isPermissionGranted.mockResolvedValue(true);
    const port = createInteractionPopupPort("desktop-app");
    expect(await port.send("Release", "Publish", true)).toBe(carries);
    expect(await port.send("Release", "Publish", false)).toBe(false);
    expect(sendNotification).toHaveBeenLastCalledWith({ title: "Release", body: "Publish" });
    vi.unstubAllGlobals();
  });

  it("opens the channel when a browser notification is clicked", async () => {
    const open = vi.fn();
    const close = vi.fn();
    const focus = vi.spyOn(window, "focus").mockImplementation(() => undefined);
    let click: (() => void) | null = null;
    vi.stubGlobal("Notification", class {
      static permission = "granted";
      set onclick(handler: () => void) { click = handler; }
      close = close;
    });
    try {
      const destination = { connectionId: "local", contextId: "workspace", channelId: "operator" };
      await createInteractionPopupPort("web-browser", open).send("Release", "Publish", false, destination);
      expect(open).not.toHaveBeenCalled();
      expect(click).toEqual(expect.any(Function));
      (click as (() => void) | null)?.();
      expect(open).toHaveBeenCalledWith(destination);
      expect(close).toHaveBeenCalledOnce();
    } finally {
      focus.mockRestore();
      vi.unstubAllGlobals();
    }
  });

  it("a browser or mobile notification never claims to carry the sound", async () => {
    isPermissionGranted.mockResolvedValue(true);
    expect(await createInteractionPopupPort("mobile-app").send("Release", "Publish", true)).toBe(false);
    const delivered = vi.fn();
    vi.stubGlobal("Notification", class { static permission = "granted"; constructor(title: string) { delivered(title); } });
    expect(await createInteractionPopupPort("web-browser").send("Release", "Publish", true)).toBe(false);
    expect(delivered).toHaveBeenCalledOnce();
    vi.unstubAllGlobals();
  });

  it("does not re-request permission once it is already granted", async () => {
    isPermissionGranted.mockResolvedValue(true);
    const port = createInteractionPopupPort("mobile-app");

    await port.send("Release automation", "Publish package", false);

    expect(requestPermission).not.toHaveBeenCalled();
    expect(sendNotification).toHaveBeenCalledTimes(1);
  });
});

describe("createInteractionSoundPort", () => {
  const originalAudioContext = globalThis.AudioContext;
  const ownedPorts: InteractionSoundPort[] = [];
  function createOwnedSoundPort() {
    const port = createInteractionSoundPort();
    ownedPorts.push(port);
    return port;
  }

  afterEach(async () => {
    await Promise.all(ownedPorts.splice(0).map((port) => port.dispose()));
    if (originalAudioContext === undefined) {
      Reflect.deleteProperty(globalThis, "AudioContext");
      return;
    }
    globalThis.AudioContext = originalAudioContext;
  });

  it("fails observably instead of silently succeeding when the context cannot leave suspended state", async () => {
    globalThis.AudioContext =
      StuckSuspendedAudioContext as unknown as typeof AudioContext;
    const port = createOwnedSoundPort();

    await expect(port.play()).rejects.toThrow(/state/i);
  });

  it("unlocks the audio context on the first user gesture and holds the unlock for later playback", async () => {
    const contexts: UnlockableAudioContext[] = [];
    globalThis.AudioContext = vi.fn(function AudioContextCtor(this: unknown) {
      const instance = new UnlockableAudioContext();
      contexts.push(instance);
      return instance;
    }) as unknown as typeof AudioContext;

    createOwnedSoundPort();
    expect(contexts).toHaveLength(0);

    window.dispatchEvent(new Event("pointerdown"));
    await Promise.resolve();
    await Promise.resolve();

    expect(contexts).toHaveLength(1);
    expect(contexts[0]?.resume).toHaveBeenCalledTimes(1);
    expect(contexts[0]?.state).toBe("running");
    window.dispatchEvent(new Event("keydown"));
    expect(contexts[0]?.resume).toHaveBeenCalledTimes(1);
  });

  it("plays through the context that a prior gesture already unlocked, without creating a second one", async () => {
    const contexts: UnlockableAudioContext[] = [];
    globalThis.AudioContext = vi.fn(function AudioContextCtor(this: unknown) {
      const instance = new UnlockableAudioContext();
      contexts.push(instance);
      return instance;
    }) as unknown as typeof AudioContext;

    const port = createOwnedSoundPort();
    window.dispatchEvent(new Event("pointerdown"));
    await Promise.resolve();
    await Promise.resolve();

    await port.play();

    expect(contexts).toHaveLength(1);
    expect(contexts[0]?.createBufferSource).toHaveBeenCalledTimes(1);
    expect(contexts[0]?.decodeAudioData.mock.calls[0]?.[0].byteLength).toBeGreaterThan(0);
    await port.play();
    expect(contexts[0]?.decodeAudioData).toHaveBeenCalledTimes(1);
    expect(contexts[0]?.createBufferSource).toHaveBeenCalledTimes(2);
  });

  it("disposes listeners before a gesture and refuses late playback without acquiring a context", async () => {
    const constructor = vi.fn(function AudioContextCtor() { return new UnlockableAudioContext(); });
    globalThis.AudioContext = constructor as unknown as typeof AudioContext;
    const port = createOwnedSoundPort();
    await port.dispose();
    window.dispatchEvent(new Event("pointerdown"));
    window.dispatchEvent(new Event("keydown"));
    await port.play();
    expect(constructor).toHaveBeenCalledTimes(0);
  });

  it.each([false, true])("closes once and never plays when disposal wins an asynchronous resume (reject=%s)", async (rejectResume) => {
    const context = new UnlockableAudioContext();
    let resume: (() => void) | undefined;
    context.resume.mockImplementation(() => new Promise<void>((resolve, reject) => {
      resume = () => rejectResume ? reject(new Error("Context closed")) : resolve();
    }));
    globalThis.AudioContext = vi.fn(function AudioContextCtor() { return context; }) as unknown as typeof AudioContext;
    const port = createOwnedSoundPort();
    const playback = port.play();
    await Promise.all([port.dispose(), port.dispose()]);
    resume?.();
    await playback;
    await port.play();
    window.dispatchEvent(new Event("keydown"));
    expect(context.close).toHaveBeenCalledTimes(1);
    expect(context.createBufferSource).toHaveBeenCalledTimes(0);
    expect(context.resume).toHaveBeenCalledTimes(1);
  });
});
