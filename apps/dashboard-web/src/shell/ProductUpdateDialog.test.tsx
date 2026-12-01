// @vitest-environment jsdom

import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it, vi } from "vitest";
import type { ProductUpdateSummary } from "@/generated/ui/schemas";
import { ProductUpdateDialog } from "./ProductUpdateDialog";

let updateDialogOpen = true;
let summary: ProductUpdateSummary = {
  current_product_version: "0.0.1",
  current_backend_version: "0.0.1",
  latest_product_version: "0.0.2",
  status: "available",
  detail: "Perdura 0.0.2 is available.",
  guided_upgrade: {
    title: "Upgrade on the host machine",
    summary: "Use the host-local CLI or reinstall path.",
    steps: ["Run `perdura update --check`.", "Follow the reinstall guide."],
    primary_command: "perdura update --check",
    primary_url: "https://example.invalid/docs",
  },
};

vi.mock("@/app/useProductUpdateSummary", () => ({
  useProductUpdateSummary: () => ({
    data: summary,
  }),
}));

vi.mock("@/app/workspaceShellStore", () => ({
  useWorkspaceShellStore: () => ({
    updateDialogOpen,
    setUpdateDialogOpen: () => undefined,
  }),
}));

describe("ProductUpdateDialog", () => {
  it("renders guided-upgrade content for browser runtimes", () => {
    updateDialogOpen = true;
    summary = {
      current_product_version: "0.0.1",
      current_backend_version: "0.0.1",
      latest_product_version: "0.0.2",
      status: "available",
      detail: "Perdura 0.0.2 is available.",
      guided_upgrade: {
        title: "Upgrade on the host machine",
        summary: "Use the host-local CLI or reinstall path.",
        steps: ["Run `perdura update --check`.", "Follow the reinstall guide."],
        primary_command: "perdura update --check",
        primary_url: "https://example.invalid/docs",
      },
    };

    const markup = renderToStaticMarkup(<ProductUpdateDialog />);

    expect(markup).toContain("Product update");
    expect(markup).toContain("0.0.1");
    expect(markup).toContain("0.0.2");
    expect(markup).not.toContain("Backend");
    expect(markup).toContain("Use the host-local CLI or reinstall path.");
    expect(markup).toContain("perdura update --check");
  });

  it("renders the desktop app's manual download plan", () => {
    updateDialogOpen = true;
    summary = {
      ...summary,
      guided_upgrade: {
        title: "Download the new desktop app",
        summary: "The desktop app does not update itself.",
        steps: ["Download the new .dmg.", "Replace the app in /Applications."],
        primary_command:
          'xattr -dr com.apple.quarantine "/Applications/Perdura Dashboard.app"',
        primary_url: "https://github.com/R0k1e/perdura-agent/releases/latest",
      },
    };

    const markup = renderToStaticMarkup(<ProductUpdateDialog />);

    expect(markup).toContain("The desktop app does not update itself.");
    expect(markup).toContain("Replace the app in /Applications.");
    expect(markup).toContain("xattr -dr com.apple.quarantine");
    expect(markup).toContain('href="https://github.com/R0k1e/perdura-agent/releases/latest"');
    expect(markup).toContain("Open the upgrade page");
  });
});
