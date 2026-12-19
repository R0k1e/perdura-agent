/**
 * The one display rule for a CodeRun: its place in the Context's conversation,
 * `number`, counted from one. Every surface that names a CodeRun to a person
 * shows this number; the Run that executed the CodeRun is attribution beside it.
 */
export function codeRunNumber(number: number): number {
  return number + 1;
}
