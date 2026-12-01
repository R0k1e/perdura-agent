import { t } from "@/infra/i18n";
import { FilterToolbar } from "@/primitives/DashboardLayout";
import { SearchField } from "@/primitives/SearchField";
import { PluginCatalogFiltersControl } from "./PluginCatalogFilters";
import type {
  PluginCatalogFilterOptions,
  PluginCatalogFilters,
} from "./PluginsRouteFilterOptions";

/** One search input, then the status filter on the same line. */
export function PluginCatalogToolbar({
  filters,
  onFiltersChange,
  onSearchQueryChange,
  options,
  searchQuery,
}: {
  filters: PluginCatalogFilters;
  onFiltersChange: (filters: PluginCatalogFilters) => void;
  onSearchQueryChange: (query: string) => void;
  options: PluginCatalogFilterOptions;
  searchQuery: string;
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
      <PluginCatalogFiltersControl
        filters={filters}
        onFiltersChange={onFiltersChange}
        options={options}
      />
    </FilterToolbar>
  );
}
