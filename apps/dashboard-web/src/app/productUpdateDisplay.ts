import { t } from "@/infra/i18n/t";
import type { ProductUpdateStatus, ProductUpdateSummary } from "@/generated/ui/schemas";

/**
 * Severity of the update state, derived once from the typed backend status so
 * every surface (sidebar dot, Settings row, update dialog) grades it the same
 * way instead of re-reading raw payload fields.
 */
export type ProductUpdateTone = "available" | "current" | "unpublished" | "unknown";

type ProductUpdateDisplay = {
  backendVersionLabel: string;
  currentVersion: string;
  latestVersionLabel: string;
  showUpdateAvailable: boolean;
  showBackendVersion: boolean;
  startupNotice: string | null;
  statusText: string;
  tone: ProductUpdateTone;
};

const STATUS_TONES: Readonly<Record<ProductUpdateStatus, ProductUpdateTone>> = {
  available: "available",
  "up-to-date": "current",
  unpublished: "unpublished",
  unknown: "unknown",
};

export function resolveProductUpdateDisplay(
  summary: ProductUpdateSummary | null | undefined,
): ProductUpdateDisplay | null {
  if (summary === null || summary === undefined) {
    return null;
  }

  const tone = STATUS_TONES[summary.status];
  const latestVersionLabel =
    summary.latest_product_version ??
    (tone === "unpublished"
      ? t("app.productUpdate.noReleaseVersion")
      : t("app.productUpdate.unknownVersion"));
  const startupNotice =
    tone === "available"
      ? t("app.productUpdate.guidedNotice", { version: latestVersionLabel })
      : null;
  const statusText =
    tone === "available"
      ? t("app.productUpdate.availableStatus", { version: latestVersionLabel })
      : tone === "current"
        ? t("app.productUpdate.currentStatus", { version: summary.current_product_version })
        : tone === "unpublished"
          ? t("app.productUpdate.unpublishedStatus")
          : t("app.productUpdate.unknownStatus");

  return {
    backendVersionLabel:
      summary.current_backend_version ?? t("app.productUpdate.unknownVersion"),
    currentVersion: summary.current_product_version,
    latestVersionLabel,
    showUpdateAvailable: tone === "available" && summary.latest_product_version !== null,
    showBackendVersion:
      summary.current_backend_version !== null &&
      summary.current_backend_version !== summary.current_product_version,
    startupNotice,
    statusText,
    tone,
  };
}
