const WORK_ID_PREFIX = "work:";
// The canonical shape check used by renderers (e.g. a
// Handle's free-form identity/details fields) can recognize a work item
// reference without duplicating the prefix literal.
export function isWorkItemId(value: string): boolean {
  return value.startsWith(WORK_ID_PREFIX);
}
