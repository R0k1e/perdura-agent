import { describe, expect, it } from "vitest";
import type { ProductUpdateSummary } from "@/generated/ui/schemas";
import { resolveProductUpdateDisplay } from "./productUpdateDisplay";

describe("resolveProductUpdateDisplay", () => {
  it("returns null when no summary is available", () => {
    expect(resolveProductUpdateDisplay(undefined)).toBeNull();
    expect(resolveProductUpdateDisplay(null)).toBeNull();
  });

  it("projects guided upgrade copy and backend-version visibility", () => {
    expect(
      resolveProductUpdateDisplay({
        current_product_version: "0.0.1",
        current_backend_version: "0.0.0-host",
        latest_product_version: null,
        status: "available",
        detail: "Perdura update is available.",
        guided_upgrade: {
          title: "Upgrade on the host machine",
          summary: "Use the host-local CLI or reinstall path.",
          steps: ["Run `perdura update --check`."],
          primary_command: "perdura update --check",
          primary_url: null,
        },
      }),
    ).toEqual({
      backendVersionLabel: "0.0.0-host",
      currentVersion: "0.0.1",
      latestVersionLabel: "unknown",
      showUpdateAvailable: false,
      showBackendVersion: true,
      startupNotice:
        "Perdura unknown is available. Open Settings → General → Update for upgrade instructions.",
      tone: "available",
      statusText: "Perdura unknown is available.",
    });
  });

  it("grades the update state from the typed backend status", () => {
    const baseSummary: Omit<ProductUpdateSummary, "status"> = {
      current_product_version: "0.0.2",
      current_backend_version: "0.0.2",
      latest_product_version: "0.0.2",
      detail: "Perdura 0.0.2 is up to date.",
      guided_upgrade: {
        title: "Upgrade",
        summary: "Follow the upgrade guide.",
        steps: ["Upgrade."],
        primary_command: null,
        primary_url: null,
      },
    };

    expect(
      resolveProductUpdateDisplay({ ...baseSummary, status: "up-to-date" })?.tone,
    ).toBe("current");
    expect(
      resolveProductUpdateDisplay({ ...baseSummary, status: "up-to-date" })?.startupNotice,
    ).toBeNull();
    expect(
      resolveProductUpdateDisplay({
        ...baseSummary,
        latest_product_version: null,
        status: "unknown",
        detail: "Failed to query published GitHub Releases: HTTP 503.",
      })?.tone,
    ).toBe("unknown");

    const unpublished = resolveProductUpdateDisplay({
      ...baseSummary,
      latest_product_version: null,
      status: "unpublished",
      detail: "No published GitHub Release was found.",
    });
    expect(unpublished?.tone).toBe("unpublished");
    expect(unpublished?.startupNotice).toBeNull();
    expect(unpublished?.showUpdateAvailable).toBe(false);
  });
});
