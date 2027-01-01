export type ScopedSettingsTarget =
  | { scope: "instance" }
  | { scope: "context"; contextId: string; inferenceId: string | null };
