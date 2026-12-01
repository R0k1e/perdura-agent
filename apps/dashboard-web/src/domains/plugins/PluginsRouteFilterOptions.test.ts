import { describe, expect, it } from "vitest";
import { PluginSurface } from "@/generated/ui/schemas";
import {
  buildPluginCatalogFilterOptions,
  DEFAULT_PLUGIN_CATALOG_FILTERS,
  groupPluginFamiliesByType,
  PLUGIN_STATUS_FILTERS,
  pluginInstanceStatus,
  pluginMatchesCatalogFilters,
  pluginPrimaryType,
  pluginSurfaceType,
} from "./PluginsRouteFilterOptions";
import type {
  PluginBindingsViewOutput,
  PluginBindingViewOutput,
  DashboardPluginCatalogFamilyViewOutput,
  PluginArtifactLocation,
} from "@/generated/ui/schemas";

const emptyBindings: PluginBindingsViewOutput = {
  instance: [],
};

function family(
  name: string,
  artifactLocation: PluginArtifactLocation,
  surfaces: PluginSurface[],
): DashboardPluginCatalogFamilyViewOutput {
  return {
    name,
    latest_version: "1.0.0",
    versions: [{
      version: "1.0.0",
      description: `${name} description`,
      display_description: `${name} description`,
      artifact_location: artifactLocation,
      components: [],
      removable: artifactLocation === "catalog", core: false,
      content_digest: "a".repeat(64),
      surfaces,
    }],
  };
}

function binding(name: string, state: Partial<PluginBindingViewOutput> = {}): PluginBindingViewOutput {
  return {
    name,
    version: "1.0.0",
    content_digest: "a".repeat(64),
    load_state: "loaded",
    config_state: "ready",
    enabled_surfaces: ["tool"],
    ...state,
  };
}

describe("plugin types", () => {
  it("reads every declared surface as exactly the approved type", () => {
    expect(Object.fromEntries(PluginSurface.options.map((surface) => [surface, pluginSurfaceType(surface)]))).toEqual({
      tool: "tools",
      skill: "skills",
      provider: "model_services",
      im: "im",
      ui: "interface",
      memory: "other",
      data_plane: "other",
      message_guide: "other",
      hook: "other",
      port: "other",
      config: "other",
      filesystem_plane: "other",
    });
  });

  it("reads a plugin as the most specific type it declares", () => {
    expect(pluginPrimaryType(["tool", "im", "config"])).toBe("im");
    expect(pluginPrimaryType(["config", "provider"])).toBe("model_services");
    expect(pluginPrimaryType(["tool", "skill"])).toBe("skills");
    expect(pluginPrimaryType(["hook"])).toBe("other");
    expect(pluginPrimaryType([])).toBe("other");
  });

  it("groups each family once under its latest version's type, in the fixed group order", () => {
    const retyped = {
      ...family("retyped", "catalog", ["provider"]),
      versions: [
        family("retyped", "catalog", ["provider"]).versions[0]!,
        { ...family("retyped", "builtin", ["tool"]).versions[0]!, version: "0.9.0" },
      ],
    } satisfies DashboardPluginCatalogFamilyViewOutput;
    const groups = groupPluginFamiliesByType([
      family("skill-a", "builtin", ["skill"]),
      family("tool-a", "builtin", ["tool"]),
      retyped,
      family("ui-a", "builtin", ["ui"]),
      family("tool-b", "catalog", ["tool", "config"]),
      family("bare", "catalog", []),
    ]);
    expect(groups.map((group) => [group.type, group.families.map((member) => member.name)])).toEqual([
      ["tools", ["tool-a", "tool-b"]],
      ["model_services", ["retyped"]],
      ["skills", ["skill-a"]],
      ["interface", ["ui-a"]],
      ["other", ["bare"]],
    ]);
  });
});

describe("plugin Instance status", () => {
  it("derives status only from the Instance binding, a failed load outranking configuration", () => {
    const target = family("target", "catalog", ["tool"]);
    expect(pluginInstanceStatus(target, emptyBindings)).toBe("disabled");
    expect(pluginInstanceStatus(target, { instance: [binding("target")] })).toBe("enabled");
    expect(pluginInstanceStatus(target, { instance: [binding("target", { config_state: "required" })] })).toBe("configuration_required");
    expect(pluginInstanceStatus(target, { instance: [binding("target", { config_state: "required", load_state: "failed" })] })).toBe("load_failed");
    expect(pluginInstanceStatus(target, { instance: [binding("other", { load_state: "failed" })] })).toBe("disabled");
  });

  it("selects exactly the packages each status option counts", () => {
    const packages = [
      family("ready", "builtin", ["tool"]),
      family("unconfigured", "builtin", ["im"]),
      family("broken", "catalog", ["provider"]),
      family("unbound", "catalog", ["skill"]),
    ];
    const bindings: PluginBindingsViewOutput = {
      instance: [
        binding("ready"),
        binding("unconfigured", { config_state: "required" }),
        binding("broken", { load_state: "failed" }),
      ],
    };
    const options = buildPluginCatalogFilterOptions(packages, bindings);
    expect(options.statuses.map((option) => option.id)).toEqual([...PLUGIN_STATUS_FILTERS]);
    const visibleByStatus = Object.fromEntries(options.statuses.map((option) => {
      const visible = packages
        .filter((candidate) => pluginMatchesCatalogFilters(candidate, bindings, { ...DEFAULT_PLUGIN_CATALOG_FILTERS, status: option.id }, ""))
        .map((candidate) => candidate.name);
      expect(visible).toHaveLength(option.count);
      return [option.id, visible];
    }));
    expect(visibleByStatus).toEqual({
      all: ["ready", "unconfigured", "broken", "unbound"],
      needs_attention: ["unconfigured", "broken"],
      disabled: ["unbound"],
    });
  });
});

describe("refused packages", () => {
  it("counts a stored package this build refuses as needing action, not as disabled", () => {
    const refused = family("tally-board", "catalog", []);
    const stored = { ...refused, versions: refused.versions.map((version) => ({ ...version, refusal: "ui.mount_point: Extra inputs are not permitted" })) };
    const options = buildPluginCatalogFilterOptions([stored], emptyBindings);
    expect(Object.fromEntries(options.statuses.map((option) => [option.id, option.count]))).toEqual({ all: 1, needs_attention: 1, disabled: 0 });
  });
});

describe("catalog filters", () => {
  it("composes status and search by AND", () => {
    const target = family("target", "catalog", ["provider"]);
    const bindings: PluginBindingsViewOutput = { instance: [binding("target", { load_state: "failed" })] };
    expect(pluginMatchesCatalogFilters(target, bindings, { status: "needs_attention" }, "target")).toBe(true);
    expect(pluginMatchesCatalogFilters(target, bindings, { status: "disabled" }, "target")).toBe(false);
    expect(pluginMatchesCatalogFilters(target, bindings, { status: "needs_attention" }, "absent")).toBe(false);
  });

  it("searches name, description and surface but never the source", () => {
    const target = family("provider-probe", "catalog", ["provider"]);
    expect(pluginMatchesCatalogFilters(target, emptyBindings, DEFAULT_PLUGIN_CATALOG_FILTERS, "provider")).toBe(true);
    expect(pluginMatchesCatalogFilters(target, emptyBindings, DEFAULT_PLUGIN_CATALOG_FILTERS, "probe description")).toBe(true);
    expect(pluginMatchesCatalogFilters(target, emptyBindings, DEFAULT_PLUGIN_CATALOG_FILTERS, "imported")).toBe(false);
  });
});
