export type StatusTone = "active" | "wait" | "attention" | "danger" | "done" | "neutral";

/** The single marker for a status tone across the Dashboard, driven by the shared `--status-*` tokens. */
export function StatusDot({ tone }: { tone?: StatusTone }) {
  return (
    <span
      aria-hidden="true"
      className={`status-dot${tone ? ` is-${tone}` : ""}`}
    />
  );
}
