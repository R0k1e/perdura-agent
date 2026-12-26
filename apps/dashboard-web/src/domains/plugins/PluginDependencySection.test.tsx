// @vitest-environment jsdom

import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { createApiClient } from "@/infra/platform/apiClient";
import { t } from "@/infra/i18n/t";
import { createDashboardTestFetch } from "@/__tests__/dashboardTestFetch";
import { untilObserved } from "@/__tests__/observedUpdate";
import { PluginDependencySection } from "./PluginDependencySection";

const requirements = ["lark-oapi>=1.3.0"];
let host: { state: string; stage?: string; failure?: string } | null;
let installs: number;
let container: HTMLDivElement;
let root: Root;
let client: QueryClient;

beforeEach(async () => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  host = { state: "missing" };
  installs = 0;
  vi.stubGlobal("fetch", createDashboardTestFetch(vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    if (host === null) return new Response(null, { status: 503 });
    if (String(input).endsWith("/dependencies/install") && init?.method === "POST") {
      installs += 1;
      host = { state: "installing", stage: "packages" };
    }
    if (String(input).endsWith("/dependencies/cancel") && init?.method === "POST") host = { state: "missing" };
    return Response.json({ requirements, ...host });
  })));
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  container = document.createElement("div");
  root = createRoot(container);
  await act(async () => root.render(
    <QueryClientProvider client={client}>
      <PluginDependencySection connectionId="local" name="feishu" routeApi={createApiClient("https://plugins")} version="1.0.0" />
    </QueryClientProvider>,
  ));
});
afterEach(async () => {
  await act(async () => root.unmount());
  client.clear();
  vi.unstubAllGlobals();
});

async function shows(text: string): Promise<void> {
  await act(async () => { await vi.waitFor(() => expect(container.textContent).toContain(text), untilObserved); });
}

async function press(label: string): Promise<void> {
  await act(async () => [...container.querySelectorAll("button")].find((button) => button.textContent === label)?.click());
}

it("installs with one action and reports the plugin ready after the Host restarts", async () => {
  await shows(t("plugins.dependencies.missing", { requirements: "lark-oapi>=1.3.0" }));
  await shows("10 minutes");
  await shows("interrupted");
  await shows(t("plugins.dependencies.restarts"));
  expect(container.textContent).not.toContain("perdura plugin-deps");
  await press(t("plugins.dependencies.install"));
  await shows(t("plugins.dependencies.installing"));
  host = { state: "restarting" };
  await shows(t("plugins.dependencies.restarting"));
  host = null;
  await act(async () => { await vi.waitFor(() => expect(client.isFetching()).toBe(0), untilObserved); });
  host = { state: "ready" };
  await shows(t("plugins.dependencies.installed", { requirements: "lark-oapi>=1.3.0" }));
  expect(installs).toBe(1);
  expect(container.querySelector("button")).toBeNull();
});

it("stops a running installation and offers it again", async () => {
  await shows(t("plugins.dependencies.missing", { requirements: "lark-oapi>=1.3.0" }));
  await press(t("plugins.dependencies.install"));
  await shows(t("plugins.dependencies.installing"));
  await press(t("plugins.dependencies.cancel"));
  await shows(t("plugins.dependencies.missing", { requirements: "lark-oapi>=1.3.0" }));
  expect(installs).toBe(1);
});

it("names why an installation failed and lets the person try again", async () => {
  await shows(t("plugins.dependencies.missing", { requirements: "lark-oapi>=1.3.0" }));
  await press(t("plugins.dependencies.install"));
  host = { state: "failed", failure: "installing lark-oapi>=1.3.0 failed with exit code 1: no route to the index" };
  await shows("no route to the index");
  await press(t("plugins.dependencies.retry"));
  await shows(t("plugins.dependencies.installing"));
  expect(installs).toBe(2);
});
