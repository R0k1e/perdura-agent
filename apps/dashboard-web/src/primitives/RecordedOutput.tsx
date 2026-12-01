export enum RecordedOutputTone {
  Error = "error",
  Neutral = "neutral",
}

export function RecordedOutput({
  className,
  text,
  tone = RecordedOutputTone.Neutral,
}: {
  className?: string;
  text: string;
  tone?: RecordedOutputTone;
}) {
  return (
    <pre
      className={["recorded-output", `is-${tone}`, className]
        .filter((value) => value !== undefined)
        .join(" ")}
    >
      {text}
    </pre>
  );
}
