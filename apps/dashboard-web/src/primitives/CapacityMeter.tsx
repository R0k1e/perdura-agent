/**
 * How much of a bounded capacity is taken, drawn as a filled rail.
 *
 * Single authority for that shape wherever a surface draws one. It states a
 * proportion and nothing else: it carries no figure, no label and no unit,
 * because a rail cannot say what it is measuring and every caller already
 * states that beside it.
 *
 * `fraction` is `0…1` of the caller's own capacity, clamped — a track that
 * clips an overflow would show a full rail while its own markup claimed 137 %.
 * `null` means **nothing bounds this**, which draws an empty track: not a full
 * one, and not a measured zero. An empty track therefore has two causes, and
 * the meter deliberately cannot tell them apart — the clause beside it does,
 * which is where that knowledge already lives.
 */
export enum CapacityMeterTone {
  Ok = "ok",
  Warn = "warn",
  Danger = "danger",
  Neutral = "neutral",
}

// Two decimals of a percent. Enough that a fraction reproduces its inputs at
// any width this is drawn at, and rounded rather than raw so an exact integer
// percent stays an integer instead of arriving as 63.00000000000001.
function fillPercent(fraction: number | null): number {
  if (fraction === null) {
    return 0;
  }
  return Math.round(Math.min(1, Math.max(0, fraction)) * 10_000) / 100;
}

export function CapacityMeter({
  fraction,
  tone,
}: {
  fraction: number | null;
  tone: CapacityMeterTone;
}) {
  return (
    <div className="capacity-meter">
      <div
        className={`capacity-meter-fill is-${tone}`}
        style={{ width: `${fillPercent(fraction)}%` }}
      />
    </div>
  );
}
