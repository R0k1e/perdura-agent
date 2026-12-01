import { normalizeConnectionOrigin } from "./connectionBook";

const CONNECTION_LINK_SCHEME = "perdura:";
const CONNECTION_LINK_COMMAND = "connect";

export function parseConnectionDeepLink(link: string): string {
  let parsed: URL;
  try {
    parsed = new URL(link);
  } catch {
    throw new Error(
      `parseConnectionDeepLink: location=connectionLink; reason=invalid URL ${JSON.stringify(link)}; context=native deep-link ingress`,
    );
  }
  if (
    parsed.protocol !== CONNECTION_LINK_SCHEME ||
    parsed.hostname !== CONNECTION_LINK_COMMAND ||
    (parsed.pathname !== "" && parsed.pathname !== "/") ||
    parsed.hash.length > 0
  ) {
    throw new Error(
      `parseConnectionDeepLink: location=connectionLink; reason=expected perdura://connect, received ${JSON.stringify(link)}; context=native deep-link ingress`,
    );
  }
  const parameterEntries = [...parsed.searchParams.entries()];
  if (
    parameterEntries.length !== 1 ||
    parameterEntries[0]?.[0] !== "origin"
  ) {
    throw new Error(
      `parseConnectionDeepLink: location=connectionLink; reason=expected exactly one origin parameter; context=native deep-link ingress`,
    );
  }
  const origin = parameterEntries[0][1];
  return normalizeConnectionOrigin(origin);
}
