/**
 * Where the reader was in each conversation they left, so coming back to it
 * restores that place
 * (LCR-RETURNING-TO-A-CONVERSATION-RESTORES-THE-READER).
 *
 * Held in memory for the page's lifetime and nowhere else: a reading position
 * is not a selection, so it is not in the URL
 * (docs/architecture/dashboard-state-model.md), and it is not written to
 * browser storage, so a reload opens every conversation at its foot.
 */

/** A row of the flow, by its item key, and its top's offset from the viewport's top. */
export type ReadingAnchor = Readonly<{ itemKey: string; offset: number }>;

export type ReadingPosition = Readonly<{
  /** `null` when the reader was at the foot of the conversation. */
  anchor: ReadingAnchor | null;
  /** Execution groups the reader had opened in this conversation. */
  openGroupIds?: ReadonlySet<string>;
}>;

const positions = new Map<string, ReadingPosition>();

/** Records where the reader left the conversation `owner` names. */
export function recordReadingPosition(owner: string, position: ReadingPosition): void {
  positions.set(owner, position);
}

/** Where the reader left the conversation `owner` names, or `undefined` for one they never left. */
export function readingPositionOf(owner: string): ReadingPosition | undefined {
  return positions.get(owner);
}
