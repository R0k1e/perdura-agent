import { readConfiguredClientHost, type ClientHostKind } from "@/app/env";
export interface PlatformRuntime {
  readonly mode: ClientHostKind;
  openExternal(url: string): void;
}

function storageBackedRuntime(mode: ClientHostKind): PlatformRuntime {
  return {
    mode,
    openExternal(url: string) {
      window.open(url, "_blank", "noopener,noreferrer");
    },
  };
}

export function createPlatformRuntime(): PlatformRuntime {
  return storageBackedRuntime(readConfiguredClientHost());
}
