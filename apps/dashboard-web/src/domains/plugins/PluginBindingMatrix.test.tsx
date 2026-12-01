// @vitest-environment jsdom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { describe, expect, it, vi } from "vitest";
import { PluginBindingMatrix } from "./PluginBindingMatrix";
import { PluginBindingsView, DashboardPluginCatalogFamilyView } from "@/generated/ui/schemas";

const family = DashboardPluginCatalogFamilyView.parse({ name: "browser", latest_version: "2", versions: ["2", "1"].map((version) => ({ version, description: "Browser runtime", display_description: "Browser runtime", content_digest: "a".repeat(64), artifact_location: "catalog", components: [], removable: true, surfaces: ["tool"] })) });

describe("Instance Plugin binding choices", () => {
  it("activates an unbound version and confirms a bound-version replacement", async () => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);
    const activate = vi.fn().mockResolvedValue(undefined);
    const deactivate = vi.fn().mockResolvedValue(undefined);
    const remove = vi.fn().mockResolvedValue(undefined);
    const props = { family, busyKey: null, onActivate: activate, onDeactivate: deactivate, onDeleteVersion: remove };
    await act(async () => root.render(<PluginBindingMatrix {...props} bindings={PluginBindingsView.parse({ instance: [] })} />));
    await act(async () => container.querySelector<HTMLInputElement>('input[value="2"]')?.click());
    expect(activate).toHaveBeenCalledWith("2");
    activate.mockClear();
    await act(async () => root.render(<PluginBindingMatrix {...props} bindings={PluginBindingsView.parse({ instance: [{ name: "browser", version: "2", content_digest: "a".repeat(64), config_state: "ready", enabled_surfaces: ["tool"], load_state: "loaded" }] })} />));
    await act(async () => container.querySelector<HTMLInputElement>('input[value="1"]')?.click());
    expect(activate).not.toHaveBeenCalled();
    const confirm = Array.from(document.querySelectorAll("button")).find((button) => button.textContent === "Switch and clear configuration");
    expect(confirm).toBeDefined();
    await act(async () => confirm?.click());
    expect(activate).toHaveBeenCalledWith("1");
    await act(async () => root.unmount());
    container.remove();
  });
});

describe("Instance deactivation of built-in plugins", () => {
  const bound = (name: string) => PluginBindingsView.parse({ instance: [{ name, version: "1", content_digest: "a".repeat(64), config_state: "ready", enabled_surfaces: ["tool"], load_state: "loaded" }] });
  const builtin = (name: string, core: boolean) => DashboardPluginCatalogFamilyView.parse({ name, latest_version: "1", versions: [{ version: "1", description: "Built in", display_description: "Built in", content_digest: "a".repeat(64), artifact_location: "builtin", components: [], removable: false, core, surfaces: ["tool"] }] });
  async function render(name: string, core: boolean, unbound: boolean) {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    const container = document.createElement("div");
    const root = createRoot(container);
    const props = { busyKey: null, onActivate: vi.fn(), onDeactivate: vi.fn(), onDeleteVersion: vi.fn() };
    await act(async () => root.render(<PluginBindingMatrix {...props} family={builtin(name, core)} bindings={unbound ? PluginBindingsView.parse({ instance: [] }) : bound(name)} />));
    return { container, root };
  }
  it.each([[true, "core label"], [false, "nothing"]])("offers no unbind for a built-in (core: %s) and shows %s instead", async (core) => {
    const { container, root } = await render("primitives", core, false);
    expect([...container.querySelectorAll("button")].map((button) => button.textContent)).not.toContain("Unbind here");
    expect(container.querySelector(".plugin-core-label") !== null).toBe(core);
    await act(async () => root.unmount());
  });
});
