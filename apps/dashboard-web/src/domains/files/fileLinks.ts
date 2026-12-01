function joinPosix(base: string, relative: string): string {
  const segments = [...base.split("/"), ...relative.split("/")].filter(
    (segment) => segment !== "",
  );
  const resolved: string[] = [];
  for (const segment of segments) {
    if (segment === ".") {
      continue;
    }
    if (segment === "..") {
      resolved.pop();
      continue;
    }
    resolved.push(segment);
  }
  return resolved.join("/");
}

function directoryIndexName(relative: string): string {
  const trimmed = relative.replace(/\/+$/, "");
  return trimmed === "" ? "index.md" : `${trimmed}/index.md`;
}

// Resolves a Markdown link destination against the directory of the file that
// holds it, or against the store when the destination begins with `/`. A
// trailing slash names that directory's index.md. Shared by the Files detail
// pane, the Memory Index card, and the instance-memory views.
export function resolveRelativeFilePath(
  baseDirectory: string,
  href: string,
  storeRoot?: string,
): string {
  const destination = href.trim();
  const rooted = destination.startsWith("/");
  const remainder = rooted ? destination.slice(1) : destination;
  const base = rooted ? (storeRoot ?? "") : baseDirectory;
  const directoryTarget = remainder === "" || remainder.endsWith("/");
  const relative = directoryTarget ? directoryIndexName(remainder) : remainder;
  return joinPosix(base, relative);
}
