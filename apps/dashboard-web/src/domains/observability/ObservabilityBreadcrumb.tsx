import { t } from "@/infra/i18n/t";
import { Breadcrumb } from "@/primitives/Breadcrumb";

export function ObservabilityBreadcrumb({
  contextId,
  inferenceId,
  contextLabel,
  runLabel,
  onSelectBackend,
  onSelectContext,
}: {
  contextId: string | null;
  inferenceId: string | null;
  contextLabel: string | null;
  runLabel: string | null;
  onSelectBackend: () => void;
  onSelectContext: () => void;
}) {
  return <Breadcrumb
    ariaLabel={t("observability.systemView.breadcrumb.ariaLabel")}
    segments={[
      {
        current: contextId === null,
        label: t("observability.systemView.breadcrumb.backend"),
        onSelect: onSelectBackend,
      },
      ...(contextId === null ? [] : [{
        current: inferenceId === null,
        label: contextLabel ?? contextId,
        onSelect: onSelectContext,
      }]),
      ...(inferenceId === null ? [] : [{ current: true, label: runLabel ?? inferenceId }]),
    ]}
  />;
}
