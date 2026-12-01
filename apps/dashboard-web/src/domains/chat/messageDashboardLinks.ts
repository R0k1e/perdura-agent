import { readWorkspaceUrlSnapshot, type WorkspaceUrlSnapshot } from "@/app/workspaceUrlState";

/**
 * What a link in a message means to the Dashboard before it is read as a file.
 *
 * `dashboard` carries the Dashboard URL query to open, `application` names a
 * workspace's app by the Context and Plugin a Bridge App path holds, and
 * `inert` is any other Host service path: it never names a file.
 */
export type MessageDashboardLink =
  | Readonly<{ kind: "dashboard"; search: string }>
  | Readonly<{ kind: "application"; contextId: string; pluginName: string }>
  | Readonly<{ kind: "inert" }>;

const SCHEME = /^[a-z][a-z0-9+.-]*:/iu;
const SERVICE_PREFIXES = ["/bridge/v1", "/ui-api/v1", "/api/v1", "/dashboard"] as const;
const DASHBOARD_PATHS = new Set(["", "/", "/dashboard/ui", "/dashboard/ui/"]);
const BRIDGE_APPLICATION = /^\/bridge\/v1\/contexts\/[^/]+\/([^/]+)\/plugins\/([^/]+)(?:\/|$)/u;

function isServicePath(path: string): boolean {
  return SERVICE_PREFIXES.some((prefix) => path === prefix || path.startsWith(`${prefix}/`));
}

function decoded(segment: string): string | null {
  try { return decodeURIComponent(segment); } catch { return null; }
}

/**
 * A path read as a Dashboard place. `host` is a link on this Dashboard's own
 * origin, `path` a schemeless Host path and `elsewhere` an address on another
 * origin, which is the Dashboard's only with a Dashboard query or a Bridge App
 * path; null leaves the link its file or external meaning.
 */
function hostPlace(url: URL, written: "host" | "path" | "elsewhere"): MessageDashboardLink | null {
  const path = url.pathname;
  if (DASHBOARD_PATHS.has(path) && (written === "host" || url.searchParams.has("center") || (written === "path" && path !== "/"))) return { kind: "dashboard", search: url.search };
  const application = BRIDGE_APPLICATION.exec(path);
  if (application !== null) {
    const contextId = decoded(application[1] ?? ""), pluginName = decoded(application[2] ?? "");
    return contextId && pluginName ? { kind: "application", contextId, pluginName } : { kind: "inert" };
  }
  if (written === "host" || (written === "path" && isServicePath(path))) return { kind: "inert" };
  return null;
}

/**
 * Reads a message link as a Dashboard link: an address on this Dashboard's
 * origin, a Dashboard address elsewhere carrying `?center=`, or a schemeless
 * Dashboard query or Host service path. Every other link is null and keeps its
 * file or external meaning.
 */
export function messageDashboardLink(href: string, origin: string = globalThis.location?.origin ?? ""): MessageDashboardLink | null {
  const written = href.trim();
  if (written === "" || written.startsWith("#") || written.startsWith("//")) return null;
  if (SCHEME.test(written)) {
    let url: URL;
    try { url = new URL(written); } catch { return null; }
    if (url.protocol !== "http:" && url.protocol !== "https:") return null;
    return hostPlace(url, url.origin === origin ? "host" : "elsewhere");
  }
  if (written.startsWith("?")) return new URLSearchParams(written).has("center") ? { kind: "dashboard", search: written } : null;
  if (!written.startsWith("/")) return null;
  let url: URL;
  try { url = new URL(written, "http://host.invalid"); } catch { return null; }
  // A bare `/` without a Dashboard query is a Host folder written as a path.
  return hostPlace(url, "path");
}

/** A Dashboard link the reader can open: every reading except `inert`. */
export type OpenableDashboardLink = Exclude<MessageDashboardLink, { kind: "inert" }>;

/**
 * The Dashboard place a link opens, read by the Dashboard's own URL rules on
 * the connection the message came from: a link written for one connection
 * names the Host that sent it, which is this message's connection here.
 */
export function messageDashboardSnapshot(link: OpenableDashboardLink, connectionId: string): WorkspaceUrlSnapshot {
  const query = link.kind === "dashboard"
    ? new URLSearchParams(link.search)
    : new URLSearchParams({ center: "app", context: link.contextId, item: JSON.stringify({ kind: "application", applicationId: `context:${link.contextId}:plugin:${link.pluginName}` }) });
  if (query.has("context")) query.set("connection", connectionId);
  return readWorkspaceUrlSnapshot(`?${query.toString()}`);
}
