// @vitest-environment jsdom

import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { DashboardPluginCatalogFamilyViewOutput, PluginSurface } from "@/generated/ui/schemas";
import { PluginCatalogToolbar } from "./PluginCatalogToolbar";
import { buildPluginCatalogFilterOptions } from "./PluginsRouteFilterOptions";
import type { PluginStatusFilter } from "./PluginsRouteFilterOptions";

function family(name: string, surfaces: PluginSurface[]): DashboardPluginCatalogFamilyViewOutput {
  return {
    name,
    latest_version: "1.0.0",
    versions: [{
      version: "1.0.0",
      description: name,
      display_description: name,
      artifact_location: "builtin",
      components: [],
      removable: false, core: false,
      content_digest: "a".repeat(64),
      surfaces,
    }],
  };
}

const OPTIONS = buildPluginCatalogFilterOptions(
  [family("tool", ["tool"]), family("messaging", ["im"])],
  {
    instance: [{
      name: "messaging",
      version: "1.0.0",
      content_digest: "a".repeat(64),
      load_state: "loaded",
      config_state: "required",
      enabled_surfaces: ["im"],
    }],
  },
);

async function renderControl(status: PluginStatusFilter, onStatusChange = vi.fn()) {
  const container = document.createElement("div");
  document.body.appendChild(container);
  const root = createRoot(container);
  await act(async () => {
    root.render(
      <PluginCatalogToolbar
        onSearchQueryChange={vi.fn()}
        onStatusChange={onStatusChange}
        options={OPTIONS}
        searchQuery=""
        status={status}
      />,
    );
  });
  return { container, onStatusChange, root };
}

describe("the plugin status filter", () => {
  beforeEach(() => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  });

  afterEach(() => {
    document.body.innerHTML = "";
  });

  it("offers three pressed status segments, counting only what needs action", async () => {
    const { container, root } = await renderControl("needs_attention");

    const segments = [...container.querySelectorAll<HTMLButtonElement>("[data-filter-status]")];
    expect(segments.map((segment) => segment.dataset.filterStatus)).toEqual(["all", "needs_attention", "disabled"]);
    expect(segments.map((segment) => segment.getAttribute("aria-pressed"))).toEqual(["false", "true", "false"]);
    expect(segments.map((segment) => segment.querySelector(".plugin-filter-count")?.textContent ?? null)).toEqual([null, "1", null]);

    await act(async () => root.unmount());
  });

  it("applies the pressed status", async () => {
    const { container, onStatusChange, root } = await renderControl("all");

    await act(async () => container.querySelector<HTMLButtonElement>('[data-filter-status="disabled"]')?.click());
    expect(onStatusChange).toHaveBeenLastCalledWith("disabled");

    await act(async () => root.unmount());
  });
});
