import { useEffect, useState } from "react";
import {
  EMPTY_DESKTOP_RUNTIME_STATUS,
  watchDesktopRuntimeStatus,
  type DesktopRuntimeStatus,
} from "@/infra/platform/desktopRuntime";

export function useDesktopRuntimeStatus(enabled: boolean): DesktopRuntimeStatus {
  const [status, setStatus] = useState<DesktopRuntimeStatus>(
    EMPTY_DESKTOP_RUNTIME_STATUS,
  );

  useEffect(() => {
    if (!enabled) {
      setStatus(EMPTY_DESKTOP_RUNTIME_STATUS);
      return;
    }
    let cancelled = false;
    let unlisten: (() => void) | null = null;
    void watchDesktopRuntimeStatus((next) => {
      if (cancelled) {
        return;
      }
      if (
        typeof next.attachedOrigin === "string" &&
        next.attachedOrigin.length > 0 &&
        window.__PERDURA_DESKTOP__
      ) {
        window.__PERDURA_DESKTOP__.runtimeOrigin = next.attachedOrigin;
      }
      setStatus(next);
    }).then((stop) => {
      if (cancelled) {
        stop();
        return;
      }
      unlisten = stop;
    });
    return () => {
      cancelled = true;
      unlisten?.();
    };
  }, [enabled]);

  return status;
}
