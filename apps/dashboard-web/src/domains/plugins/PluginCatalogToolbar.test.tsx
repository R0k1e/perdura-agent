// @vitest-environment jsdom

import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, describe, expect, it, vi } from "vitest";
import { PluginCatalogToolbar } from "./PluginCatalogToolbar";
import {
  buildPluginCatalogFilterOptions,
  DEFAULT_PLUGIN_CATALOG_FILTERS,
} from "./PluginsRouteFilterOptions";

const EMPTY_OPTIONS = buildPluginCatalogFilterOptions([], {
  instance: [],
});

async function renderToolbar(container: HTMLElement, searchQuery: string, onSearchQueryChange = vi.fn()) {
  const root = createRoot(container);
  await act(async () => {
    root.render(
      <PluginCatalogToolbar
        filters={DEFAULT_PLUGIN_CATALOG_FILTERS}
        onFiltersChange={vi.fn()}
        onSearchQueryChange={onSearchQueryChange}
        options={EMPTY_OPTIONS}
        searchQuery={searchQuery}
      />,
    );
  });
  return root;
}

describe("PluginCatalogToolbar", () => {
  afterEach(() => {
    document.body.innerHTML = "";
  });

  it("places one search input, then the status filter", async () => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = await renderToolbar(container, "");

    const toolbar = container.querySelector(".plugin-catalog-toolbar");
    expect(toolbar?.firstElementChild?.querySelector('input[type="search"]')).not.toBeNull();
    expect(toolbar?.lastElementChild?.querySelectorAll('button[aria-pressed]').length).toBeGreaterThan(0);
    expect(container.querySelectorAll('input[type="search"]')).toHaveLength(1);

    await act(async () => root.unmount());
  });

  it("clears a non-empty search query with the in-field clear button", async () => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    const container = document.createElement("div");
    document.body.appendChild(container);
    const onSearchQueryChange = vi.fn();
    const root = await renderToolbar(container, "webhook", onSearchQueryChange);

    const clearButton = container.querySelector<HTMLButtonElement>(".search-field-clear");
    if (clearButton === null) {
      throw new Error("PluginCatalogToolbar rendered no clear affordance for a non-empty search");
    }
    await act(async () => clearButton.click());

    expect(onSearchQueryChange).toHaveBeenCalledWith("");

    await act(async () => root.unmount());
  });
});
