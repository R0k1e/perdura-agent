// @vitest-environment jsdom
import { untilObserved } from "@/__tests__/observedUpdate";
import { act } from "react";
import { createRoot } from "react-dom/client";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { expect, it, vi } from "vitest";
import { MessageFileBody } from "./MessageFileBody";
import { MessageReferenceContext } from "./MessageReferenceCards";
import { messageDashboardSnapshot, type OpenableDashboardLink } from "./messageDashboardLinks";
import type { WorkspaceUrlSnapshot } from "@/app/workspaceUrlState";

it.each([true, false])("routes Files links and renders outside links according to local session=%s", async (localFiles) => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  const requests: { path: string }[] = [];
  const fetch = vi.fn<typeof globalThis.fetch>(async (input, options) => {
    const url = String(input);
    if (url.includes("/files/links")) return Response.json([
      { destination: "notes.md", root: "workspace", path: "notes.md" },
      { destination: "/projects/example/report.md", root: "workspace", path: "report.md" },
      { destination: "/home/person/notes.md", root: "user", path: "notes.md" },
      { destination: "/tmp/report.pdf", root: null, path: "/tmp/report.pdf" },
      { destination: "../review.sh", root: null, path: "/projects/review.sh" },
    ]);
    if (url.endsWith("/filesystem/open")) {
      requests.push(JSON.parse(String(options?.body)));
      return new Response(null, { status: 204 });
    }
    throw new Error(`Unexpected request ${url}`);
  });
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const container = document.createElement("div"), root = createRoot(container);
  const openFile = vi.fn();
  const origin = { context_id: "workspace", inference_id: "run", code_run_id: "code_run" };
  try {
    await act(async () => root.render(<QueryClientProvider client={client}>
      <MessageReferenceContext.Provider value={{ connectionId: "test", api: { fetch, url: (path) => path, rootUrl: () => "" }, openFile, localFiles }}>
        <MessageFileBody origin={origin} body="Read [notes](notes.md), [report](/projects/example/report.md), [personal notes](/home/person/notes.md), [document](/tmp/report.pdf) and [script](../review.sh)." />
      </MessageReferenceContext.Provider>
    </QueryClientProvider>));
    await act(async () => { await vi.waitFor(() => expect(container.querySelectorAll("a")).toHaveLength(localFiles ? 5 : 3), untilObserved); });
    const hrefs = [...container.querySelectorAll<HTMLAnchorElement>("a")].map((link) => link.getAttribute("href"));
    for (const href of hrefs) await act(async () => [...container.querySelectorAll<HTMLAnchorElement>("a")].find((link) => link.getAttribute("href") === href)?.click());
    expect(openFile.mock.calls).toEqual([[origin, "notes.md", "workspace"], [origin, "report.md", "workspace"], [origin, "notes.md", "user"]]);
    await act(async () => { await vi.waitFor(() => expect(requests).toEqual(localFiles ? [{ path: "/tmp/report.pdf" }, { path: "/projects/review.sh" }] : []), untilObserved); });
    expect(container.textContent).toContain("document");
    expect(container.textContent).toContain("script");
  } finally { await act(async () => root.unmount()); client.clear(); }
});

it("shows a path inside the workspace as a workspace-relative file link that opens in Files, and leaves outside paths as written", async () => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  const hostRoot = "/private/tmp/run/instance4/contexts/w1/workspace";
  const origin = { context_id: "w1", inference_id: "r1", code_run_id: "s1" };
  const fetch = vi.fn<typeof globalThis.fetch>(async (input, options) => {
    if (!String(input).includes("/files/links")) throw new Error(`Unexpected request ${String(input)}`);
    const destinations = (JSON.parse(String(options?.body)) as { destinations: string[] }).destinations;
    return Response.json(destinations.map((destination) => destination.startsWith(hostRoot) ? { destination, root: "workspace", path: destination.slice(hostRoot.length + 1) } : destination.startsWith("/") ? { destination, root: null, path: destination } : { destination, root: "workspace", path: destination }));
  });
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const container = document.createElement("div"), root = createRoot(container);
  const openFile = vi.fn();
  const body = `Done: ${hostRoot}/reports/q3.md and \`${hostRoot}/data.csv\` and /srv/archive/notes.txt`;
  try {
    await act(async () => root.render(<QueryClientProvider client={client}>
      <MessageReferenceContext.Provider value={{ connectionId: "test", api: { fetch, url: (path) => path, rootUrl: () => "" }, openFile }}>
        <MessageFileBody origin={origin} body={body} />
      </MessageReferenceContext.Provider>
    </QueryClientProvider>));
    await act(async () => { await vi.waitFor(() => expect(container.querySelector("a")).not.toBeNull(), untilObserved); });
    expect(container.textContent).not.toContain(hostRoot);
    expect(container.textContent).toContain("data.csv");
    expect(container.textContent).toContain("/srv/archive/notes.txt");
    const link = container.querySelector<HTMLAnchorElement>("a")!;
    expect(link.textContent).toBe("reports/q3.md");
    await act(async () => link.click());
    expect(openFile).toHaveBeenCalledWith(origin, "reports/q3.md", "workspace");
  } finally { await act(async () => root.unmount()); client.clear(); }
});

it("opens Dashboard links in the Dashboard and leaves Host service paths and missing paths as words", async () => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  const resolved: string[][] = [];
  const opened: string[] = [];
  const fetch = vi.fn<typeof globalThis.fetch>(async (input, options) => {
    const url = String(input);
    if (url.includes("/files/links")) {
      const destinations = (JSON.parse(String(options?.body)) as { destinations: string[] }).destinations;
      resolved.push(destinations);
      // The Host returns no outside destination that names nothing.
      return Response.json([]);
    }
    if (url.endsWith("/filesystem/open")) { opened.push(url); return new Response(null, { status: 204 }); }
    throw new Error(`Unexpected request ${url}`);
  });
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const container = document.createElement("div"), root = createRoot(container);
  const openFile = vi.fn();
  const places: WorkspaceUrlSnapshot[] = [];
  const openDashboardLink = (link: OpenableDashboardLink) => places.push(messageDashboardSnapshot(link, "test"));
  const appItem = JSON.stringify({ kind: "application", applicationId: "context:ws1:plugin:notes" });
  const appLink = `http://127.0.0.1:8471/dashboard/ui?${new URLSearchParams({ center: "app", connection: "local", context: "ws1", item: appItem }).toString()}`;
  const body = [
    `[the app](${appLink})`,
    "[bridge](/bridge/v1/contexts/grant/ws1/plugins/notes/index.html)",
    "[missing](/nowhere/report.md)",
    "[service](/ui-api/v1/contexts)",
    "[root query](/?center=apps)",
  ].join(" ");
  try {
    await act(async () => root.render(<QueryClientProvider client={client}>
      <MessageReferenceContext.Provider value={{ connectionId: "test", api: { fetch, url: (path) => path, rootUrl: () => "" }, openFile, localFiles: true, openDashboardLink }}>
        <MessageFileBody origin={{ context_id: "ws1", inference_id: "run", code_run_id: "code_run" }} body={body} />
      </MessageReferenceContext.Provider>
    </QueryClientProvider>));
    await act(async () => { await vi.waitFor(() => expect(resolved).toHaveLength(1), untilObserved); });
    expect(resolved[0]).toEqual(["/nowhere/report.md"]);
    const linkTexts = () => [...container.querySelectorAll<HTMLAnchorElement>("a")].map((link) => link.textContent);
    await act(async () => { await vi.waitFor(() => expect(linkTexts()).toEqual(["the app", "bridge", "root query"]), untilObserved); });
    // The resolution answer re-renders the body; click each link as it is rendered now.
    for (const text of ["the app", "bridge", "root query"]) {
      const link = [...container.querySelectorAll<HTMLAnchorElement>("a")].find((anchor) => anchor.textContent === text)!;
      await act(async () => link.click());
    }
    expect(places.map((place) => [place.center, place.contextTarget, place.contextFocus])).toEqual([
      ["app", { connectionId: "test", contextId: "ws1", inferenceId: null }, { kind: "application", applicationId: "context:ws1:plugin:notes" }],
      ["app", { connectionId: "test", contextId: "ws1", inferenceId: null }, { kind: "application", applicationId: "context:ws1:plugin:notes" }],
      ["apps", null, null],
    ]);
    expect(container.textContent).toContain("missing");
    expect(container.textContent).toContain("service");
    expect(openFile).not.toHaveBeenCalled();
    expect(opened).toEqual([]);
  } finally { await act(async () => root.unmount()); client.clear(); }
});

it("renders Dashboard links as words where nothing can open them", async () => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  const container = document.createElement("div"), root = createRoot(container);
  try {
    await act(async () => root.render(<MessageFileBody origin={null} body="[the app](/?center=apps) and [bridge](/bridge/v1/contexts/grant/ws1/plugins/notes/index.html)" />));
    expect(container.querySelectorAll("a")).toHaveLength(0);
    expect(container.textContent).toContain("the app");
  } finally { await act(async () => root.unmount()); }
});
