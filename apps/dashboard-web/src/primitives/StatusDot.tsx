export type StatusTone = "active" | "wait" | "attention" | "danger" | "done" | "neutral";

/**
 * `resource` paints a rotated square instead of a tone-colored circle.
 * `workitem` paints the same circle as the default, but is the hook the
 * Work Items list uses to select its own denser, hollow-ring rendering for
 * markers nested inside `.work-item-row` (`workbench.css`) — dropping the
 * class there would silently fall back to this primitive's own circle.
 * `connectivity` paints a larger hollow ring with a small filled centre —
 * reachable/offline for a backend connection, not a tone on a row.
 */
export type StatusDotKind = "workitem" | "resource" | "connectivity";

/**
 * The single authority for every status-tone marker across the Dashboard:
 * Workbench ledger rows, Work Item graph nodes, Recent Activity, Job
 * Attention, the Events row, the Job Data Plane index and the sidebar's
 * backend connectivity ring. One dot, one tone vocabulary (`StatusTone`),
 * driven by the shared `--status-*` tokens.
 */
export function StatusDot({
  kind,
  tone,
}: {
  kind?: StatusDotKind;
  tone?: StatusTone;
}) {
  return (
    <span
      aria-hidden="true"
      className={`status-dot${kind ? ` is-${kind}` : ""}${tone ? ` is-${tone}` : ""}`}
    />
  );
}
