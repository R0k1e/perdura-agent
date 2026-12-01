import { Grid } from "@/primitives/StyleUtilities";
import { t } from "@/infra/i18n/t";

/**
 * A recorded value, read rather than transported.
 *
 * A tool call's arguments, its result, a Message's payload and a Task's
 * arguments are the same thing seen in four places: something the runtime
 * recorded. They read as rows of name and value — braces, brackets and quotes
 * are JSON's syntax, not the reader's, and a payload drawn as a code block is a
 * payload drawn as its transport.
 *
 * Scalars are typed by kind rather than by punctuation, so a string `"12"`
 * never reads as the number `12`. A nested object indents under a rule instead
 * of flattening to a dotted path: the shape the value was recorded in is part
 * of what was recorded.
 */

/** How deep a nested value may indent before it reads as an outline. */
const MAX_NEST_DEPTH = 6;

// Past this a recorded string is a document, and a row that grew to hold one
// pushes every row after it off the surface. The row clamps and the value stays
// whole underneath it.
const CLAMP_CHARACTERS = 160;

function valueKind(value: unknown): string {
  if (value === null) {
    return "null";
  }
  if (typeof value === "boolean") {
    return "bool";
  }
  if (typeof value === "number") {
    return "num";
  }
  return "str";
}

/**
 * One recorded scalar as the text a reader sees. Exported because a scalar
 * drawn anywhere else — a one-line preview of a payload, say — must read the
 * same as the row this tree draws for it; two spellings of the same number
 * would be two authorities for one value.
 */
export function recordedScalarText(value: unknown): string {
  if (value === null) {
    return t("primitives.recordedValue.nullLabel");
  }
  if (typeof value === "number") {
    return value.toLocaleString("en-US");
  }
  return String(value);
}

function ScalarValue({ value }: { value: unknown }) {
  const text = recordedScalarText(value);
  const clamped = typeof value === "string" && text.length > CLAMP_CHARACTERS;
  return (
    <span
      className={`recorded-value${clamped ? " is-clamped" : ""}`}
      data-value-kind={valueKind(value)}
    >
      {text}
    </span>
  );
}

function ValueRows({ depth, value }: { depth: number; value: unknown }) {
  if (Array.isArray(value)) {
    // An empty container is a recorded fact. Dropping the row would make a
    // value that carried one read like a value that did not.
    if (value.length === 0) {
      return <ScalarValue value="[]" />;
    }
    return (
      <Grid columns="implicit" gap="tight" className="recorded-value-rows">
        {value.map((entry, index) => (
          <ValueRow depth={depth} key={index} name={String(index)} value={entry} />
        ))}
      </Grid>
    );
  }
  if (typeof value === "object" && value !== null) {
    const entries = Object.entries(value);
    if (entries.length === 0) {
      return <ScalarValue value="{}" />;
    }
    return (
      <Grid columns="implicit" gap="tight" className="recorded-value-rows">
        {entries.map(([name, entry]) => (
          <ValueRow depth={depth} key={name} name={name} value={entry} />
        ))}
      </Grid>
    );
  }
  return <ScalarValue value={value} />;
}

function ValueRow({
  depth,
  name,
  value,
}: {
  depth: number;
  name: string;
  value: unknown;
}) {
  const nested = value !== null && typeof value === "object";
  // Past the depth limit the value is stated as the text it is rather than
  // indented further, so a deeply recursive payload cannot walk off the row.
  if (nested && depth >= MAX_NEST_DEPTH) {
    return (
      <Grid align="baseline" columns="implicit" gap="tight-normal" className="recorded-value-row">
        <span className="recorded-value-key">{name}</span>
        <ScalarValue value={JSON.stringify(value)} />
      </Grid>
    );
  }
  return (
    <Grid align="baseline" columns="implicit" gap="tight-normal" className="recorded-value-row">
      <span className="recorded-value-key">{name}</span>
      {nested ? (
        <div className="recorded-value-nest">
          <ValueRows depth={depth + 1} value={value} />
        </div>
      ) : (
        <ScalarValue value={value} />
      )}
    </Grid>
  );
}

export function RecordedValue({ value }: { value: unknown }) {
  const bare = value === null || typeof value !== "object";
  return (
    <Grid columns="implicit" gap="tight" className={`recorded-value-tree${bare ? " is-bare" : ""}`}>
      <ValueRows depth={0} value={value} />
    </Grid>
  );
}
