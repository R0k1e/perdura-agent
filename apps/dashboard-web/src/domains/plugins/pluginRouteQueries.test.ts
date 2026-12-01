import { describe, expect, it } from "vitest";
import {
  activatePluginUiApiV1PluginsNameVersionActivatePost,
  deactivatePluginUiApiV1PluginsNameDeactivatePost,
  getPluginConfigUiApiV1PluginsNameVersionConfigGet,
  pluginCatalogUiApiV1PluginsCatalogGet,
} from "@/generated/ui/client";
import {
  parsePluginConfigView,
  pluginConfigurationQueryKey,
} from "./pluginRouteQueries";

const common = {
  config_state: "ready" as const,
  inheritance_units: [],
  inherited_sources: [],
  local_values: {},
  name: "configured-plugin",
  optional: [],
  owner_id: "local",
  owner_kind: "instance" as const,
  read_only: false,
  removals: [],
  required: [],
  version: "2.0.0",
};

describe("Plugin configuration generated boundary", () => {
  it.each([
    {
      ...common,
      editor_kind: "generic" as const,
      runtime_view: null,
      values: { endpoint: "https://service.invalid" },
    },
    {
      ...common,
      editor_kind: "browser" as const,
      runtime_view: null,
      values: {
        backend: "playwright_chromium" as const,
        has_touch: false,
        headless: true,
      },
    },
    {
      ...common,
      editor_kind: "im" as const,
      runtime_view: { profiles: [] },
      values: { profiles: [] },
    },
    {
      ...common,
      editor_kind: "mcp" as const,
      runtime_view: null,
      values: { servers: [] },
    },
    {
      ...common,
      editor_kind: "web_search" as const,
      runtime_view: null,
      values: {
        configured_keys: [],
        providers: ["tavily" as const],
        ready_providers: [],
      },
    },
  ])("validates the $editor_kind generated variant", (view) => {
    expect(parsePluginConfigView(view).editor_kind).toBe(view.editor_kind);
  });

  it("rejects unknown and structurally invalid variants", () => {
    expect(() => parsePluginConfigView({ ...common, editor_kind: "unsupported" })).toThrow();
    expect(() => parsePluginConfigView({
      ...common,
      editor_kind: "browser",
      values: { backend: "playwright_chromium", has_touch: false, headless: "yes" },
    })).toThrow();
  });
});

function recordingJsonFetch(
  body: object,
  record: (requestUrl: string) => void,
): typeof globalThis.fetch {
  return async (input) => {
    record(String(input));
    return new Response(JSON.stringify(body), {
      headers: { "content-type": "application/json" },
      status: 200,
    });
  };
}

describe("Instance Plugin HTTP boundary", () => {
  it("keys the exact package version within a connection", () => {
    expect(pluginConfigurationQueryKey("remote", "calculator", "2.0.0")).toEqual(["plugins", "configuration", "remote", "calculator", "2.0.0"]);
  });
  it("reads the Instance catalog and exact package configuration without work ownership", async () => {
    const urls: string[] = [];
    await pluginCatalogUiApiV1PluginsCatalogGet(undefined, recordingJsonFetch({ bindings: { instance: [] }, packages: [] }, (url) => urls.push(url)));
    await getPluginConfigUiApiV1PluginsNameVersionConfigGet("calculator", "2.0.0", undefined, recordingJsonFetch({ ...common, editor_kind: "generic", runtime_view: null, values: {} }, (url) => urls.push(url)));
    expect(urls).toEqual(["/ui-api/v1/plugins/catalog", "/ui-api/v1/plugins/calculator/2.0.0/config"]);
  });
  it("keeps lifecycle commands on the Instance boundary", async () => {
    const urls: string[] = [];
    await activatePluginUiApiV1PluginsNameVersionActivatePost("browser", "2.0.0", undefined, recordingJsonFetch({ activation_message_id: "activation", name: "browser", scope: "instance", status: "active", version: "2.0.0" }, (url) => urls.push(url)));
    await deactivatePluginUiApiV1PluginsNameDeactivatePost("browser", undefined, recordingJsonFetch({ name: "browser", scope: "instance", status: "inactive" }, (url) => urls.push(url)));
    expect(urls).toEqual(["/ui-api/v1/plugins/browser/2.0.0/activate", "/ui-api/v1/plugins/browser/deactivate"]);
  });
});
