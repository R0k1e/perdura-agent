import { Row } from "@/primitives/StyleUtilities";
import type {
  PluginCatalogFilterOptions,
  PluginCatalogFilters,
} from "@/domains/plugins/PluginsRouteFilterOptions";
import { t } from "@/infra/i18n";

/**
 * Status as one segmented control. Only Needs attention carries a count: it is
 * the one number that asks the reader to act. Type is not a filter; the list
 * groups by it instead.
 */
export function PluginCatalogFiltersControl({
  filters,
  onFiltersChange,
  options,
}: {
  filters: PluginCatalogFilters;
  onFiltersChange: (filters: PluginCatalogFilters) => void;
  options: PluginCatalogFilterOptions;
}) {
  return (
    <Row gap="tight" className="plugin-status-filter" role="group" aria-label={t("plugins.filters.status")}>
      {options.statuses.map((option) => (
        <button
          aria-pressed={filters.status === option.id}
          data-filter-status={option.id}
          key={option.id}
          onClick={() => onFiltersChange({ ...filters, status: option.id })}
          type="button"
        >
          {option.label}
          {option.id === "needs_attention" ? (
            <span className="plugin-filter-count">{option.count}</span>
          ) : null}
        </button>
      ))}
    </Row>
  );
}
