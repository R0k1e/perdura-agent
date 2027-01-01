// @vitest-environment jsdom

import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it } from "vitest";
import type { LocalizedSettingsDocument as DashboardScopedSettingsDocumentView } from "./settingsPresentation";
import { t } from "@/infra/i18n/t";
import { HealthItemList } from "@/primitives/HealthItemList";
import { SystemPathsInHealthCards } from "./SystemSection";

const documentView: DashboardScopedSettingsDocumentView = {
  scope: "instance",
  context_id: null,
  inference_id: null,
  revision: null,
  lineage: [],
  read_only: false,
  surfaces: [],
  fields: [
    {
      key: "system.repo_root",
      section: "system",
      title: "Repo root",
      description: "Redundant path explanation.",
      control_kind: "path",
      editable: false,
      secret: false,
      supported_scopes: ["instance"],
      metadata: null,
      local_value: null,
      effective_value: "/workspace/project",
      inherited_from: "builtin",
    },
  ],
};

describe("System paths", () => {
  beforeEach(() => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  });

  afterEach(() => {
    document.body.innerHTML = "";
  });

  it("shows each path with a copy control inside the health card it belongs to, and no separate list", async () => {
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);
    const item = (id: string, title: string) => ({ id, title, status: "ok" as const, message: title, code: null, guide: "", requires_sudo: false });

    await act(async () => {
      root.render(
        <SystemPathsInHealthCards anchorId="settings-group-system-paths" document={documentView}>
          <HealthItemList items={[item("instance.dir", "Instance directory"), item("default_config.readable", "Default configuration")]} />
        </SystemPathsInHealthCards>,
      );
    });

    expect(container.querySelector("#settings-group-system-paths")).not.toBeNull();
    const cards = [...container.querySelectorAll(".health-item")];
    expect(cards.map((card) => card.querySelectorAll(".settings-path-value").length)).toEqual([0, 1]);
    expect(container.querySelectorAll(".settings-path-value")).toHaveLength(1);
    expect(cards[1]?.querySelector('[id="settings-field-system.repo_root"]')?.textContent).toBe("Repo root");
    const value = cards[1]?.querySelector<HTMLElement>(".settings-path-value code");
    expect(value?.textContent).toBe("/workspace/project");
    const copy = cards[1]?.querySelector<HTMLButtonElement>(".settings-path-value button");
    expect(copy?.getAttribute("aria-label")).toBe(
      t("primitives.settingsDisplay.copyValueButton", { label: "/workspace/project" }),
    );
    // The field's description is not rendered beside its value.
    expect(container.textContent).not.toContain(documentView.fields[0]!.description);

    await act(async () => root.unmount());
  });
});
