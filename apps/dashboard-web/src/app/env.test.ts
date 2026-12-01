import { afterEach, describe, expect, it, vi } from "vitest";
import { readConfiguredClientHost } from "./env";

afterEach(() => {
  vi.unstubAllGlobals();
  vi.unstubAllEnvs();
});

describe("readConfiguredClientHost", () => {
  it("keeps explicit mobile-app identity inside the Android Tauri host", () => {
    vi.stubGlobal("window", { __TAURI_INTERNALS__: {} });
    vi.stubEnv("VITE_PERDURA_CLIENT_HOST", "mobile-app");
    expect(readConfiguredClientHost()).toBe("mobile-app");
  });

  it("keeps explicit desktop-app identity inside the desktop Tauri host", () => {
    vi.stubGlobal("window", { __TAURI__: {} });
    vi.stubEnv("VITE_PERDURA_CLIENT_HOST", "desktop-app");
    expect(readConfiguredClientHost()).toBe("desktop-app");
  });

  it("uses web-browser for a served browser regardless of viewport host", () => {
    vi.stubGlobal("window", {});
    vi.stubEnv("VITE_PERDURA_CLIENT_HOST", "web-browser");
    expect(readConfiguredClientHost()).toBe("web-browser");
  });

  it("falls back to web-browser when no host identity is injected", () => {
    vi.stubGlobal("window", {});
    vi.stubEnv("VITE_PERDURA_CLIENT_HOST", "");
    expect(readConfiguredClientHost()).toBe("web-browser");
  });

  it("rejects a Tauri host with no explicit app identity", () => {
    vi.stubGlobal("window", { __TAURI_INTERNALS__: {} });
    vi.stubEnv("VITE_PERDURA_CLIENT_HOST", "");
    expect(() => readConfiguredClientHost()).toThrow(
      "Tauri host requires VITE_PERDURA_CLIENT_HOST",
    );
  });
});
