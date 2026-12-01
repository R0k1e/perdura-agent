// @vitest-environment jsdom

import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, describe, expect, it, vi } from "vitest";
import type {
  PluginBindingsViewOutput,
  DashboardPluginCatalogFamilyViewOutput,
} from "@/generated/ui/schemas";
import { PluginCatalogList } from "./PluginCatalogList";

const families: readonly DashboardPluginCatalogFamilyViewOutput[] = [
  {
    latest_version: "1.0.0",
    name: "browser",
    versions: [{
      content_digest: "a".repeat(64),
      description: "Browser automation",
      display_description: "Browser automation",
      artifact_location: "builtin",
      components: [],
      removable: false, core: false,
      surfaces: ["tool"],
      version: "1.0.0",
    }],
  },
  {
    latest_version: "2.0.0",
    name: "mcp",
    versions: [{
      content_digest: "b".repeat(64),
      description: "MCP servers",
      display_description: "MCP servers",
      artifact_location: "catalog",
      components: [],
      removable: true, core: false,
      surfaces: ["provider"],
      version: "2.0.0",
    }],
  },
];

const bindings: PluginBindingsViewOutput = {
  instance: [],
};

describe("PluginCatalogList", () => {
  it("presents known built-ins with friendly names while retaining exact package identity and description", async () => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    const container = document.createElement("div"); document.body.append(container);
    const root = createRoot(container);
    const builtin = { ...families[0]!, name: "email" };
    const thirdParty = { ...families[1]!, name: "email" };
    try {
      await act(async () => root.render(<PluginCatalogList families={[builtin]} selectedName="email" onSelect={() => {}} />));
      expect(container.querySelector(".plugin-row-name")?.textContent).toBe("Email");
      expect(container.querySelector(".plugin-row-id")?.textContent).toBe("email");
      expect(container.querySelector(".plugin-row-desc")?.textContent).toBe("Browser automation");
      expect(container.querySelector("[title]")).toBeNull();
      await act(async () => root.render(<PluginCatalogList families={[thirdParty]} selectedName="email" onSelect={() => {}} />));
      expect(container.querySelector(".plugin-row-name")?.textContent).toBe("email");
      expect(container.querySelector(".plugin-row-id")).toBeNull();
      expect(container.querySelector(".plugin-row-desc")?.textContent).toBe("MCP servers");
    } finally { await act(async () => root.unmount()); }
  });

  afterEach(() => {
    document.body.innerHTML = "";
  });

  it("keeps Context binding labels and unavailable bound packages selectable in the shared list", async () => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    const selected = vi.fn();
    const container = document.createElement("div"); document.body.appendChild(container);
    const root = createRoot(container);
    await act(async () => root.render(<PluginCatalogList families={families} unavailableNames={["retained-provider"]} selectedName="retained-provider" onSelect={selected} versionLabel={(name) => name === "browser" ? "Bound version 0.9.0" : "Not bound"} />));
    const rows = [...container.querySelectorAll<HTMLButtonElement>('[role="option"]')];
    expect(rows).toHaveLength(3);
    expect(rows[0]?.textContent).toContain("Bound version 0.9.0");
    expect(rows[1]?.textContent).toContain("Not bound");
    expect(rows[2]?.getAttribute("aria-selected")).toBe("true");
    await act(async () => rows[2]?.click());
    expect(selected).toHaveBeenCalledWith("retained-provider");
    await act(async () => root.unmount());
  });

  it("renders each family as one selection control without lifecycle actions", async () => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    const onSelect = vi.fn();
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);

    await act(async () => root.render(
      <PluginCatalogList
        bindings={bindings}
        families={families}
        onSelect={onSelect}
        selectedName="browser"
      />,
    ));

    const options = container.querySelectorAll<HTMLButtonElement>('[role="option"]');
    expect(options).toHaveLength(2);
    expect(options[0]?.getAttribute("aria-selected")).toBe("true");
    expect(options[1]?.getAttribute("aria-selected")).toBe("false");
    expect(container.textContent).not.toContain("Activate");
    expect(container.textContent).not.toContain("Remove");

    await act(async () => options[1]?.click());
    expect(onSelect).toHaveBeenCalledOnce();
    expect(onSelect).toHaveBeenCalledWith("mcp");

    await act(async () => root.unmount());
  });

  it("groups rows under their type and states an Instance status only where it is an exception", async () => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);
    const surfaced = (name: string, surfaces: DashboardPluginCatalogFamilyViewOutput["versions"][number]["surfaces"]): DashboardPluginCatalogFamilyViewOutput => ({
      ...families[0]!,
      name,
      versions: [{ ...families[0]!.versions[0]!, description: `${name} description`, surfaces }],
    });
    const listed = [
      surfaced("ready", ["tool"]),
      surfaced("unconfigured", ["im"]),
      surfaced("broken", ["tool"]),
      surfaced("unbound", ["provider"]),
    ];
    const bound = (name: string, state: Partial<PluginBindingsViewOutput["instance"][number]> = {}) => ({
      name,
      version: "1.0.0",
      content_digest: "a".repeat(64),
      load_state: "loaded" as const,
      config_state: "ready" as const,
      enabled_surfaces: [],
      ...state,
    });
    const statusBindings: PluginBindingsViewOutput = {
      instance: [bound("ready"), bound("unconfigured", { config_state: "required" }), bound("broken", { load_state: "failed" })],
    };

    await act(async () => root.render(
      <PluginCatalogList
        bindings={statusBindings}
        families={listed}
        onSelect={vi.fn()}
        selectedName={null}
      />,
    ));

    const groups = [...container.querySelectorAll<HTMLElement>('[role="listbox"] > [role="group"]')].map((group) => ({
      count: group.querySelector(".plugin-catalog-group-count")?.textContent,
      rows: [...group.querySelectorAll<HTMLElement>('[role="option"]')].map((row) => ({
        name: row.dataset.pluginName,
        fields: [...row.querySelectorAll<HTMLElement>(".plugin-catalog-row-content > *")].map((field) => [...field.classList].find(name => name.startsWith("plugin-row-"))),
        tone: row.querySelector<HTMLElement>(".plugin-row-status")?.dataset.tone ?? null,
      })),
      type: group.dataset.pluginType,
    }));
    const identityAndDescription = ["plugin-row-identity", "plugin-row-desc"];
    const withStatus = [...identityAndDescription, "plugin-row-status"];
    expect(groups).toEqual([
      { count: "2", type: "tools", rows: [
        { name: "ready", fields: identityAndDescription, tone: null },
        { name: "broken", fields: withStatus, tone: "danger" },
      ] },
      { count: "1", type: "model_services", rows: [{ name: "unbound", fields: withStatus, tone: "neutral" }] },
      { count: "1", type: "im", rows: [{ name: "unconfigured", fields: withStatus, tone: "attention" }] },
    ]);

    await act(async () => root.unmount());
  });
});
