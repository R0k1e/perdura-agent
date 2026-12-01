/** One named value of a result whose body is a JSON object. */
export type SubmissionField = Readonly<{ name: string; value: string; structured: boolean }>;

const FENCED_JSON = /^```(?:json)?\s*\n([\s\S]*)\n```$/u;

function parsedBody(text: string): unknown {
  const body = text.trim();
  const source = FENCED_JSON.exec(body)?.[1] ?? body;
  if (!source.startsWith("{") && !source.startsWith("[")) return undefined;
  try {
    return JSON.parse(source) as unknown;
  } catch {
    return undefined;
  }
}

/** The named fields of a JSON object body; null for every other body, which reads as a document. */
export function submissionFields(text: string): readonly SubmissionField[] | null {
  const parsed = parsedBody(text);
  if (typeof parsed !== "object" || parsed === null || Array.isArray(parsed)) return null;
  const entries = Object.entries(parsed);
  if (entries.length === 0) return null;
  return entries.map(([name, value]) => {
    const structured = typeof value === "object" && value !== null;
    return { name, structured, value: typeof value === "string" ? value : JSON.stringify(value, null, structured ? 2 : undefined) };
  });
}

/** A JSON list has no names to show, so it is shown formatted rather than as one run of text. */
export function formattedJsonList(text: string): string | null {
  const parsed = parsedBody(text);
  return Array.isArray(parsed) ? JSON.stringify(parsed, null, 2) : null;
}
