/**
 * The desktop shell's view of the local Runtime it started.
 *
 * The shell injects its launch origin before page scripts run. An attachment,
 * launch refusal, output and exit arrive in one status snapshot. Connection
 * state publishes an attached origin to clients and streams together.
 */

export const DESKTOP_RUNTIME_STATUS_EVENT = "perdura://desktop-runtime-status";
const DESKTOP_RUNTIME_STATUS_COMMAND = "desktop_runtime_status";

export type DesktopRuntimeRefusal = {
  kind: "translocated" | "version_mismatch";
  command: string;
};

export type DesktopRuntimeExit = {
  code: number | null;
  signal: number | null;
};

export type DesktopRuntimeOutputLine = {
  stream: "stdout" | "stderr";
  message: string;
};

export type DesktopRuntimeStatus = {
  refusal: DesktopRuntimeRefusal | null;
  exit: DesktopRuntimeExit | null;
  output: readonly DesktopRuntimeOutputLine[];
  attachedOrigin?: string | null;
};

type DesktopShellGlobals = {
  runtimeOrigin?: unknown;
};

declare global {
  interface Window {
    __PERDURA_DESKTOP__?: DesktopShellGlobals;
  }
}

export const EMPTY_DESKTOP_RUNTIME_STATUS: DesktopRuntimeStatus = {
  refusal: null,
  exit: null,
  output: [],
};

export function desktopRuntimeOrigin(): string {
  const origin = window.__PERDURA_DESKTOP__?.runtimeOrigin;
  if (typeof origin !== "string" || origin.length === 0) {
    throw new Error(
      "desktopRuntimeOrigin: location=desktopRuntime; reason=the desktop shell did not provide its Runtime origin; context=window.__PERDURA_DESKTOP__.runtimeOrigin",
    );
  }
  return origin;
}

export function runtimeOutputText(status: DesktopRuntimeStatus): string {
  return status.output.map((line) => line.message).join("\n");
}

/** How far a conversion is, while that is the last thing the Runtime said. */
export function runtimeUpgradeProgress(status: DesktopRuntimeStatus): string | null {
  return status.output.at(-1)?.message.split("[upgrade progress] ")[1] ?? null;
}

export async function readDesktopRuntimeStatus(): Promise<DesktopRuntimeStatus> {
  const core = await import("@tauri-apps/api/core");
  return core.invoke<DesktopRuntimeStatus>(DESKTOP_RUNTIME_STATUS_COMMAND);
}

export async function readDesktopApiToken(): Promise<string> {
  const core = await import("@tauri-apps/api/core");
  return core.invoke<string>("desktop_api_token");
}

/**
 * Subscribe first, then read the snapshot, so a change between the two is never
 * lost: whichever arrives later wins, and both are complete snapshots.
 */
export async function watchDesktopRuntimeStatus(
  onStatus: (status: DesktopRuntimeStatus) => void,
): Promise<() => void> {
  const events = await import("@tauri-apps/api/event");
  let receivedEvent = false;
  const unlisten = await events.listen<DesktopRuntimeStatus>(
    DESKTOP_RUNTIME_STATUS_EVENT,
    (event) => {
      receivedEvent = true;
      onStatus(event.payload);
    },
  );
  const snapshot = await readDesktopRuntimeStatus();
  if (!receivedEvent) {
    onStatus(snapshot);
  }
  return unlisten;
}
