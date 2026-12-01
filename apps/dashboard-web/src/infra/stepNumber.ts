/**
 * The one display rule for a Step: its place in the Context's conversation,
 * `step_seq`, counted from one. Every surface that names a Step to a person
 * shows this number; the Run that executed the Step is attribution beside it.
 */
export function stepNumber(stepSeq: number): number {
  return stepSeq + 1;
}
