// @vitest-environment jsdom

import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it } from "vitest";
import type {
  DashboardPluginDetailViewOutput,
  DashboardPluginProviderViewOutput,
} from "@/generated/ui/schemas";
import type { ApiClient } from "@/infra/platform/apiClient";
import type { PluginSurfaceSectionProps } from "./pluginCapabilityModel";
import { ProviderSurfaceSection } from "./ProviderSurfaceSection";

const stubApi: ApiClient = {
  rootUrl: () => "http://backend.invalid",
  url: (path: string) => `http://backend.invalid${path}`,
  fetch: () => Promise.reject(new Error("not used by ProviderSurfaceSection")),
};

function detailWithProviders(
  providers: DashboardPluginProviderViewOutput[],
): DashboardPluginDetailViewOutput {
  return {
    components: [],
    data_plane: { contributions: [] },
    filesystem: [],
    handles: [],
    hooks: [],
    mcp_servers: [],
  warnings: [],
    message_definitions: [],
    message_guides: [],
    name: "example",
    plugin_dependencies: [],
    providers,
    python_dependencies: [],
    skills: [],
    tools: [],
    version: "1.0.0",
  };
}

function baseProps(
  detail: DashboardPluginDetailViewOutput,
): PluginSurfaceSectionProps {
  return {
    configuration: { fields: [], imProfileCount: 0, status: "ready" },
    connectionId: "connection-1",
    detail,
    name: detail.name,
    ports: { ports: [], status: "ready" },
    routeApi: stubApi,
    version: detail.version,
  };
}

describe("ProviderSurfaceSection", () => {
  beforeEach(() => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  });

  afterEach(() => {
    document.body.innerHTML = "";
  });

  it("gives a provider with nothing to disclose a static row and no caret", async () => {
    const detail = detailWithProviders([
      {
        capabilities: [],
        catalog_provider_names: [],
        description: "Routes chat completions.",
        name: "chat",
        provider_names: [],
        tokenizer_label: "",
      },
    ]);
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);

    await act(async () => {
      root.render(<ProviderSurfaceSection {...baseProps(detail)} />);
    });

    // A row with nothing to expand renders no <details> and no caret — the
    // static summary branch of CapabilityRow, not a DisclosurePanel promising
    // a body it cannot fill.
    expect(container.querySelector("details")).toBeNull();
    expect(container.querySelector(".perdura-disclosure-caret")).toBeNull();
    expect(container.querySelector(".plugin-capability-item-summary--static")).not.toBeNull();
    expect(container.textContent).toContain("chat");
    expect(container.textContent).toContain("Routes chat completions.");

    await act(async () => {
      root.unmount();
    });
  });

  it("still discloses a provider whose capabilities carry real content", async () => {
    const detail = detailWithProviders([
      {
        capabilities: [
          {
            account_usage_access_mode: "none",
            auth_copy: "",
            auth_label: "",
            credential_mode: "api_key",
            debug_request_path: "chat/completions",
            login_hint: "",
            media_capabilities: [],
            provider_name: "openai",
            provides_auth_status: false,
            provides_model_listing: false,
            quick_setup_hint: "",
            supports_prompt_cache: false,
            supports_server_side_search: false,
          },
        ],
        catalog_provider_names: [],
        description: "Routes chat completions.",
        name: "chat",
        provider_names: [],
        tokenizer_label: "",
      },
    ]);
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);

    await act(async () => {
      root.render(<ProviderSurfaceSection {...baseProps(detail)} />);
    });

    const disclosure = container.querySelector("details");
    expect(disclosure).not.toBeNull();
    expect(container.querySelector(".perdura-disclosure-caret")).not.toBeNull();

    await act(async () => {
      root.unmount();
    });
  });
});
