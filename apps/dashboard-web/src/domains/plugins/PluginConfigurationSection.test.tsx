// @vitest-environment jsdom

import { act } from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it } from "vitest";
import { PluginConfigurationSection } from "./PluginConfigurationSection";

const config = {
  name: "ledger",
  version: "1.0.0",
  owner_kind: "instance",
  owner_id: "local",
  read_only: false,
  config_state: "required",
  required: [],
  optional: [],
  local_values: {},
  inherited_sources: [],
  inheritance_units: [],
  removals: [],
  editor_kind: "generic",
  values: {},
};

describe("PluginConfigurationSection", () => {
  let container: HTMLDivElement;
  let root: Root;

  beforeEach(() => {
    Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });
    container = document.createElement("div");
    document.body.append(container);
    root = createRoot(container);
  });

  afterEach(async () => {
    await act(async () => root.unmount());
    container.remove();
  });

  async function show(refused: object | null) {
    const routeApi = {
      fetch: async () => new Response(JSON.stringify({ ...config, refused_configuration: refused }), { headers: { "content-type": "application/json" } }),
      rootUrl: () => "",
      url: (path: string) => path,
    };
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    await act(async () => root.render(
      <QueryClientProvider client={client}>
        <PluginConfigurationSection connectionId="local" name="ledger" version="1.0.0" routeApi={routeApi} />
      </QueryClientProvider>,
    ));
    await act(async () => { await new Promise((resolve) => setTimeout(resolve, 0)); });
  }

  it("shows why a saved configuration is refused, with the values that were saved", async () => {
    await show({ refusal: "endpoint is reserved", values: { endpoint: "https://ledger.example.test" } });

    const refused = container.querySelector(".plugin-refused");
    expect(refused?.querySelector("code")?.textContent).toBe("endpoint is reserved");
    expect(refused?.querySelector("dl")?.textContent).toContain("https://ledger.example.test");
  });

  it("shows no refusal for a configuration in effect", async () => {
    await show(null);

    expect(container.querySelector(".plugin-configuration, section, form")).not.toBeNull();
    expect(container.querySelector(".plugin-refused")).toBeNull();
  });
});
