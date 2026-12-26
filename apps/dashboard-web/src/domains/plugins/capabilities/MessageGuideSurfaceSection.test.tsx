// @vitest-environment jsdom

import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it } from "vitest";
import type {
  DashboardPluginDetailViewOutput,
  MessageDefinitionSchemaOutput,
} from "@/generated/ui/schemas";
import type { ApiClient } from "@/infra/platform/apiClient";
import type { PluginSurfaceSectionProps } from "./pluginCapabilityModel";
import { MessageGuideSurfaceSection } from "./MessageGuideSurfaceSection";

const stubApi: ApiClient = {
  rootUrl: () => "http://backend.invalid",
  url: (path: string) => `http://backend.invalid${path}`,
  fetch: () => Promise.reject(new Error("not used by MessageGuideSurfaceSection")),
};

function detailWithDefinitions(
  definitions: MessageDefinitionSchemaOutput[],
): DashboardPluginDetailViewOutput {
  return {
    components: [],
    data_plane: { contributions: [] },
    filesystem: [],
    handles: [],
    hooks: [],
    mcp_servers: [],
  warnings: [],
    message_definitions: definitions,
    message_guides: [],
    name: "example",
    plugin_dependencies: [],
    providers: [],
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

describe("MessageGuideSurfaceSection", () => {
  beforeEach(() => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  });

  afterEach(() => {
    document.body.innerHTML = "";
  });

  it("gives a message definition with no fields and no nested models a static row and no caret", async () => {
    const detail = detailWithDefinitions([
      {
        name: "Sentinel",
        nested_models: [],
        schema_version: 1,
        scope: "context",
        top_level_fields: [],
      },
    ]);
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);

    await act(async () => {
      root.render(<MessageGuideSurfaceSection {...baseProps(detail)} />);
    });

    expect(container.querySelector("details")).toBeNull();
    expect(container.querySelector(".perdura-disclosure-caret")).toBeNull();
    expect(container.querySelector(".plugin-capability-item-summary--static")).not.toBeNull();
    expect(container.textContent).toContain("Sentinel");

    await act(async () => {
      root.unmount();
    });
  });

  it("still discloses a message definition that declares top-level fields", async () => {
    const detail = detailWithDefinitions([
      {
        name: "Greeting",
        nested_models: [],
        schema_version: 1,
        scope: "context",
        top_level_fields: [
          { description: "", name: "text", required: true, type: "str" },
        ],
      },
    ]);
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);

    await act(async () => {
      root.render(<MessageGuideSurfaceSection {...baseProps(detail)} />);
    });

    expect(container.querySelector("details")).not.toBeNull();
    expect(container.querySelector(".perdura-disclosure-caret")).not.toBeNull();

    await act(async () => {
      root.unmount();
    });
  });

  it("gives a nested model with no fields and no enum values a static row and no caret", async () => {
    const detail = detailWithDefinitions([
      {
        name: "Envelope",
        nested_models: [{ fields: [], name: "Empty", values: [] }],
        schema_version: 1,
        scope: "context",
        top_level_fields: [
          { description: "", name: "payload", required: true, type: "Empty" },
        ],
      },
    ]);
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);

    await act(async () => {
      root.render(<MessageGuideSurfaceSection {...baseProps(detail)} />);
    });

    // The outer "Envelope" definition row is also `.plugin-capability-item`
    // and its own textContent contains "Empty" (its nested model's name), so
    // the match is narrowed to the row whose own name is exactly "Empty"
    // rather than the first ancestor that merely contains that text.
    const nestedRow = [...container.querySelectorAll(".plugin-capability-item")].find(
      (row) => row.querySelector(".plugin-capability-item-name")?.textContent === "Empty",
    );
    expect(nestedRow).not.toBeUndefined();
    expect(nestedRow?.querySelector("details")).toBeNull();
    expect(nestedRow?.querySelector(".perdura-disclosure-caret")).toBeNull();
    expect(nestedRow?.querySelector(".plugin-capability-item-summary--static")).not.toBeNull();

    await act(async () => {
      root.unmount();
    });
  });
});
