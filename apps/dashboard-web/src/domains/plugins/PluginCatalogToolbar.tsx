import { t } from "@/infra/i18n";
import { FilterToolbar } from "@/primitives/DashboardLayout";
import { SearchField } from "@/primitives/SearchField";
import { Row } from "@/primitives/StyleUtilities";
import type { PluginCatalogFilterOption, PluginStatusFilter } from "./PluginsRouteFilterOptions";

/**
 * One search input, then the status filter on the same line. Only Needs
 * attention carries a count: it is the one number that asks the reader to act.
 */
export function PluginCatalogToolbar({
  onStatusChange,
  onSearchQueryChange,
  options,
  searchQuery,
  status,
}: {
  onStatusChange: (status: PluginStatusFilter) => void;
  onSearchQueryChange: (query: string) => void;
  options: readonly PluginCatalogFilterOption[];
  searchQuery: string;
  status: PluginStatusFilter;
}) {
  return (
    <FilterToolbar className="plugin-catalog-toolbar" label={t("plugins.filters.toolbarAria")} search={(
      <SearchField
        ariaLabel={t("plugins.catalog.searchAria")}
        clearAriaLabel={t("plugins.catalog.clearSearch")}
        onChange={(event) => onSearchQueryChange(event.target.value)}
        onClear={() => onSearchQueryChange("")}
        placeholder={t("plugins.catalog.searchPlaceholder")}
        value={searchQuery}
      />
    )}>
      <Row gap="tight" className="plugin-status-filter" role="group" aria-label={t("plugins.filters.status")}>
        {options.map((option) => (
          <button aria-pressed={status === option.id} data-filter-status={option.id} key={option.id} onClick={() => onStatusChange(option.id)} type="button">
            {option.label}
            {option.id === "needs_attention" ? <span className="plugin-filter-count">{option.count}</span> : null}
          </button>
        ))}
      </Row>
    </FilterToolbar>
  );
}
