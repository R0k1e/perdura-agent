export const dashboardAssetBase = "/dashboard/app/";
export const dashboardEntryPath = "/dashboard/ui";

export function rewriteDashboardEntryRequest(requestUrl) {
  if (
    requestUrl !== dashboardEntryPath &&
    !requestUrl.startsWith(`${dashboardEntryPath}?`)
  ) {
    return undefined;
  }
  return `${dashboardAssetBase}${requestUrl.slice(dashboardEntryPath.length)}`;
}

/**
 * The Origin the dev proxy forwards to its API target.
 *
 * The proxy rewrites Host to the target, so a request the browser sent
 * same-origin to the dev server would arrive with a foreign Origin and the
 * backend's same-origin rule would refuse it. Such a request is forwarded with
 * the target's own origin; any other Origin is forwarded as sent, so a
 * cross-site request is still refused by the backend.
 */
export function proxiedRequestOrigin(origin, devServerHost, apiTarget) {
  if (origin === undefined) return undefined;
  let originHost;
  try {
    originHost = new URL(origin).host;
  } catch {
    return origin;
  }
  return originHost === devServerHost ? new URL(apiTarget).origin : origin;
}
