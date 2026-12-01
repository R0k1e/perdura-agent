/**
 * What the reader is looking at inside the observability surface. The focused
 * Step is part of the scope, not of a panel: activating an attention group has
 * to land on the Step that failed, and that is one movement rather than a
 * selection plus a scroll.
 *
 * This is component state, and deliberately not addressable. The surface renders
 * in the workspace's own document and shares its query string, whose sole writer
 * is `app/workspaceUrlState.ts` — it renders that string from the workspace
 * snapshot alone, so a parameter no snapshot field names does not survive the
 * next workspace write. A surface that appended its own parameters would be a
 * second writer of one URL, and the loser of every race with the first.
 * Addressing this scope therefore means stating it as workspace snapshot fields,
 * not as a private encoding beside them
 * (docs/architecture/dashboard-state-model.md).
 */
export type ObservabilityScope = {
  readonly contextId: string | null;
  readonly runId: string | null;
  readonly stepIdx: number | null;
  readonly stepId?: string | null;
};

/** Where the surface opens: the backend as a whole, no Context named yet. */
export const EMPTY_SCOPE: ObservabilityScope = {
  contextId: null,
  runId: null,
  stepIdx: null,
};
