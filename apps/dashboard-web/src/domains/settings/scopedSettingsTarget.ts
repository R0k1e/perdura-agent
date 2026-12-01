export type ScopedSettingsTarget =
  | { scope: "instance" }
  | { scope: "context"; contextId: string; runId: string | null };
