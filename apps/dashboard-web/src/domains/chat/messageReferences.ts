import { markdownLinkDestinations } from "@/primitives/MarkdownBlock";
import { resolveRelativeFilePath } from "@/domains/files/fileLinks";
import { messageDashboardLink } from "./messageDashboardLinks";

/** A workspace file a message links, by its path from the sending Run's working directory. */
export type MessageReference = Readonly<{ path: string }>;

const SCHEME = /^[a-z][a-z0-9+.-]*:/iu;

/** Whether a relative destination stays inside the directory it is read from. */
function staysInside(destination: string): boolean {
  let depth = 0;
  for (const segment of destination.split("/")) {
    if (segment === "" || segment === ".") continue;
    depth += segment === ".." ? -1 : 1;
    if (depth < 0) return false;
  }
  return true;
}

export function fileReference(href: string): MessageReference | null {
  const destination = href.trim().split(/[#?]/u)[0] ?? "";
  if (destination === "" || destination.startsWith("//") || SCHEME.test(destination)) return null;
  // An absolute path is a Host path, and a path above the working directory leaves
  // the workspace: neither has a workspace file the Dashboard can show.
  if (destination.startsWith("/") || !staysInside(destination)) return null;
  const path = resolveRelativeFilePath("", destination);
  return path === "" ? null : { path };
}

/** Schemeless file destinations, before the Host places them in its Files roots; a Dashboard link or Host service path is none. */
export function messageFileDestinations(body: string): readonly string[] {
  return [...new Set(markdownLinkDestinations(body).flatMap((href) => {
    if (messageDashboardLink(href) !== null) return [];
    const destination = href.trim().split(/[#?]/u)[0] ?? "";
    return destination === "" || destination.startsWith("//") || SCHEME.test(destination) ? [] : [destination];
  }))];
}
