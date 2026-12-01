// @vitest-environment jsdom

import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { t } from "@/infra/i18n/t";
import { SetupEntryBlock } from "./SetupEntryBlock";

const setSetupOverlayOpen = vi.fn();

vi.mock("@/app/workspaceShellStore", () => ({
  useWorkspaceShellStore: () => ({ setSetupOverlayOpen }),
}));

describe("Setup entry", () => {
  beforeEach(() => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    setSetupOverlayOpen.mockClear();
  });

  afterEach(() => {
    document.body.innerHTML = "";
  });

  it("offers one always-available way back into the first-run flow", async () => {
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);

    await act(async () => {
      root.render(<SetupEntryBlock anchorId="settings-group-setup-entry" />);
    });

    const rowLabels = Array.from(
      container.querySelectorAll<HTMLElement>(".setting-row-label strong"),
    ).map((label) => label.textContent);
    expect(rowLabels).toEqual([t("setup.setupEntryBlock.rowLabel")]);

    const buttons = Array.from(container.querySelectorAll("button"));
    expect(buttons.map((button) => button.textContent)).toEqual([t("setup.setupEntryBlock.reopenButton")]);
    expect(buttons[0]?.disabled).toBe(false);

    await act(async () => buttons[0]?.click());
    expect(setSetupOverlayOpen).toHaveBeenCalledWith(true);

    await act(async () => root.unmount());
  });

  it("reports no implementation note and no setup progress state", async () => {
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);

    await act(async () => {
      root.render(<SetupEntryBlock anchorId="settings-group-setup-entry" />);
    });

    expect(container.textContent).not.toContain("First-run flow stays outside");
    expect(container.textContent).not.toContain("overlay");
    expect(container.textContent).not.toContain("Setup status could not be loaded");
    expect(container.querySelector(".failure-note")).toBeNull();
    expect(container.querySelector(".status-note")).toBeNull();

    await act(async () => root.unmount());
  });
});
