const clientHostKinds = [
  "web-browser",
  "desktop-app",
  "mobile-app",
] as const;

export type ClientHostKind = (typeof clientHostKinds)[number];

function isTauriRuntime(): boolean {
  return (
    typeof window !== "undefined" &&
    ("__TAURI_INTERNALS__" in window || "__TAURI__" in window)
  );
}

function isClientHostKind(value: string): value is ClientHostKind {
  return clientHostKinds.includes(value as ClientHostKind);
}

export function readConfiguredClientHost(): ClientHostKind {
  const rawHost = import.meta.env.VITE_PERDURA_CLIENT_HOST ?? "";
  if (isTauriRuntime()) {
    if (rawHost !== "desktop-app" && rawHost !== "mobile-app") {
      throw new Error(
        "readConfiguredClientHost: Tauri host requires VITE_PERDURA_CLIENT_HOST=desktop-app or mobile-app; " +
          `received ${rawHost || "<empty>"}`,
      );
    }
    return rawHost;
  }
  if (rawHost === "desktop-app" || rawHost === "mobile-app") {
    throw new Error(
      "readConfiguredClientHost: desktop-app and mobile-app require a Tauri host; " +
        `received ${rawHost}`,
    );
  }
  if (isClientHostKind(rawHost)) {
    return rawHost;
  }
  return "web-browser";
}
