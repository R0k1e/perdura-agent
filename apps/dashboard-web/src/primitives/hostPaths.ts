/**
 * Absolute paths an Agent wrote into a message, and how they read once the part
 * that points inside the Context's own files is dropped. Display only: the
 * stored text is never rewritten.
 */

// An absolute path starts a word, so a URL's `//`, `and/or` and `1/2` never match.
// It ends before trailing sentence punctuation and a preview's own ellipsis.
const HOST_PATH = /(?<![\w/.:~\\-])(?<!\]\()(?:[A-Za-z]:[\\/][^\s<>"'`()[\]*…]*|\/[^\s<>"'`()[\]*/…]+\/[^\s<>"'`()[\]*…]*)(?<![\s.,;:!?])/gu;

/** The absolute paths a text writes outside any link destination, once each. */
export function hostPathCandidates(text: string): readonly string[] {
  return [...new Set(text.match(HOST_PATH) ?? [])];
}

/** A resolved Host path: the root of the viewed Context it falls in, and where inside it. */
export type ResolvedHostPath = Readonly<{ destination: string; root: "workspace" | "agent" | "user" | null; path: string }>;

/** Absolute path to the path it has inside the Context's workspace or the Personal directory; anything else is left out. */
export function insideContextPaths(links: readonly ResolvedHostPath[]): ReadonlyMap<string, ResolvedHostPath> {
  return new Map(links.filter(link => (link.root === "workspace" || link.root === "user") && link.path !== "").map(link => [link.destination, link]));
}

/** The text with every mapped absolute path replaced by the path inside its root. */
export function replaceHostPaths(text: string, labels: ReadonlyMap<string, string>): string {
  if (labels.size === 0) return text;
  return text.replace(HOST_PATH, match => labels.get(match) ?? match);
}

// Code and links are read as written; only prose can take a link of its own.
const PROTECTED = /(```[\s\S]*?```|`[^`\n]+`|\[[^\]\n]*\]\([^)\n]*\))/u;

/**
 * A message body whose in-workspace absolute paths read as workspace-relative
 * ones. A bare path in prose becomes a link to that file, so it opens like any
 * other workspace file the message links; in code or a link label it is the
 * relative text alone.
 */
export function relativizeMessageBody(body: string, resolved: ReadonlyMap<string, ResolvedHostPath>): string {
  if (resolved.size === 0) return body;
  const labels = new Map([...resolved].map(([destination, link]) => [destination, link.path]));
  return body.split(PROTECTED).map((segment, index) => {
    if (index % 2 === 0) {
      return segment.replace(HOST_PATH, match => {
        const link = resolved.get(match);
        return link === undefined ? match : link.root === "workspace" ? `[${link.path}](${link.path})` : link.path;
      });
    }
    const split = segment.startsWith("[") ? segment.lastIndexOf("](") : segment.length;
    return replaceHostPaths(segment.slice(0, split), labels) + segment.slice(split);
  }).join("");
}
