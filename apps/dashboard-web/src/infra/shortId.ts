// Single authority for abbreviating an opaque identifier for display. A value at
// or below the threshold is shown verbatim; a longer one collapses to a head + a
// single ellipsis + tail so a long hash reads as a compact token. The full value
// is never lost here: callers keep it recoverable through their copy affordance
// and hover title.
const SHORT_ID_THRESHOLD = 12;
const HEAD_LENGTH = 6;
const TAIL_LENGTH = 4;

export function shortId(value: string): string {
  if (value.length <= SHORT_ID_THRESHOLD) {
    return value;
  }
  return `${value.slice(0, HEAD_LENGTH)}…${value.slice(-TAIL_LENGTH)}`;
}
