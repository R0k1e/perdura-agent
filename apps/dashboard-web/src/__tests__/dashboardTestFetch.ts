import { dashboardContractHeader, dashboardContractIdentity } from "@/infra/platform/apiClient";

/** Supplies the Host contract handshake around a domain test's business transport. */
export function createDashboardTestFetch(businessFetch: typeof fetch, options: { delegateSession?: boolean } = {}): typeof fetch {
  return async (input, init) => {
    const url = new URL(input instanceof Request ? input.url : String(input), "http://localhost");
    const method = (init?.method ?? (input instanceof Request ? input.method : "GET")).toUpperCase();
    if (url.pathname === "/ui-api/v1/auth/session" && method === "GET" && !options.delegateSession) {
      return new Response(null, { status: 204, headers: { [dashboardContractHeader]: dashboardContractIdentity } });
    }
    const response = await businessFetch(input, init);
    if (url.pathname.startsWith("/ui-api/v1/")) {
      response.headers.set(dashboardContractHeader, dashboardContractIdentity);
    }
    return response;
  };
}
