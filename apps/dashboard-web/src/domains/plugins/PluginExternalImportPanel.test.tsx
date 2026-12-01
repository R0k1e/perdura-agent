// @vitest-environment jsdom

import { untilObserved } from "@/__tests__/observedUpdate";
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ApiError } from "@/infra/platform/apiError";
import { PluginExternalImportPanel } from "./PluginExternalImportPanel";

const mockDiscoverCandidates = vi.fn();
const mockImportSelected = vi.fn();
const mockAdmitPackage = vi.fn();
const mockInspect = vi.fn();

vi.mock("@/generated/ui/client", () => ({
  admitPluginPackageUiApiV1PluginsPackagePost: (...args: unknown[]) => mockAdmitPackage(...args),
  discoverExternalPluginCandidatesUiApiV1PluginsImportCandidatesGet: (...args: unknown[]) =>
    mockDiscoverCandidates(...args),
  importExternalPluginsUiApiV1PluginsImportSelectedPost: (...args: unknown[]) =>
    mockImportSelected(...args),
  inspectExternalPluginContentsUiApiV1PluginsImportContentsGet: (...args: unknown[]) =>
    mockInspect(...args),
}));

const routeApi = {
  rootUrl: () => "",
  url: (path: string) => path,
  fetch: vi.fn(),
};

const candidatesView = {
  sources: [
    { available: true, installed_count: 1, source: "codex" },
    { available: false, installed_count: 0, message: "Claude CLI unavailable", source: "claude_code" },
  ],
  candidates: [
    {
      candidate_id: "codex:local-tool",
      description: "A local Codex plugin",
      enabled: true,
      kind: "installed",
      name: "local-tool",
      source: "codex",
      status: "ready",
      version: "1.0.0",
    },
    {
      candidate_id: "codex:pdf",
      description: "Read and verify PDF files",
      enabled: true,
      kind: "marketplace_package",
      name: "pdf",
      source: "codex",
      status: "already_imported",
      version: "26.805.11740",
    },
    {
      candidate_id: "codex:legacy-tool",
      description: "",
      enabled: false,
      kind: "marketplace_package",
      name: "legacy-tool",
      reason: "unsupported_source_host",
      source: "codex",
      status: "unsupported",
      version: null,
    },
    {
      candidate_id: "codex:linear",
      author: "Linear Team",
      category: "Productivity",
      homepage: "https://linear.example/plugin",
      repository: "https://github.com/openai/plugins",
      source_path: "plugins/linear",
      description: "Linear issues",
      enabled: true,
      kind: "marketplace_package",
      name: "linear",
      source: "codex",
      status: "checked_at_import",
      version: null,
    },
  ],
};

// Filters the same way `PluginUseCases.dashboard_external_candidates` filters
// server-side, so tests can assert the panel renders exactly the server's
// response rather than re-deriving a client-side subset of it.
function serverCandidates(params?: { kind?: string; query?: string; source?: string }) {
  const normalizedQuery = params?.query?.toLowerCase();
  return {
    sources: candidatesView.sources,
    candidates: candidatesView.candidates.filter((candidate) => {
      if (params?.source !== undefined && candidate.source !== params.source) {
        return false;
      }
      if (params?.kind !== undefined && candidate.kind !== params.kind) {
        return false;
      }
      if (normalizedQuery === undefined) {
        return true;
      }
      return candidate.name.toLowerCase().includes(normalizedQuery)
        || candidate.description.toLowerCase().includes(normalizedQuery);
    }),
  };
}

function renderPanel() {
  const container = document.createElement("div");
  document.body.appendChild(container);
  const root = createRoot(container);
  const onCatalogChanged = vi.fn().mockResolvedValue(undefined);
  const onClose = vi.fn();
  const onError = vi.fn();
  return {
    container,
    onCatalogChanged,
    onClose,
    onError,
    root,
    render: () => act(async () => {
      root.render(
        <PluginExternalImportPanel
          onCatalogChanged={onCatalogChanged}
          onClose={onClose}
          onError={onError}
          open
          routeApi={routeApi}
        />,
      );
    }),
  };
}

// The source filter renders through the shared `Select` primitive, which
// positions its popover through floating-ui (observes element size) and
// scrolls the active option into view on open — jsdom implements neither, so
// both are stubbed the same way primitives/Select.test.tsx stubs them.
class TestResizeObserver implements ResizeObserver {
  observe() {}
  unobserve() {}
  disconnect() {}
}

describe("PluginExternalImportPanel", () => {
  beforeEach(() => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    globalThis.ResizeObserver = TestResizeObserver;
    Element.prototype.scrollIntoView = vi.fn();
    mockDiscoverCandidates.mockImplementation(
      async (params?: { kind?: string; query?: string; source?: string }) => serverCandidates(params),
    );
    mockImportSelected.mockResolvedValue({
      results: [{
        candidate_id: "codex:local-tool",
        error: null,
        receipt: {
          artifact_location: "catalog",
          content_digest: "a".repeat(64),
          name: "local-tool",
          status: "installed",
          version: "1.0.0",
          warnings: ["Dropped unsupported component."],
        },
      }, {
        candidate_id: "codex:failed",
        error: "Package changed after discovery.",
        receipt: null,
      }],
    });
    mockAdmitPackage.mockResolvedValue({
      artifact_location: "catalog",
      content_digest: "b".repeat(64),
      name: "zip-tool",
      status: "installed",
      version: "1.0.0",
      warnings: [],
    });
  });

  afterEach(() => {
    document.body.innerHTML = "";
    vi.clearAllMocks();
  });

  it("selects an installed candidate and submits only its opaque id", async () => {
    const view = renderPanel();
    await view.render();

    const checkbox = view.container.querySelector<HTMLInputElement>('input[type="checkbox"]');
    if (checkbox === null) {
      throw new Error("PluginExternalImportPanel rendered no candidate checkbox");
    }
    await act(async () => checkbox.click());
    const importButton = view.container.querySelector<HTMLButtonElement>(
      ".dialog-actions button.btn--primary",
    );
    if (importButton === null) {
      throw new Error("PluginExternalImportPanel rendered no selected import button");
    }
    await act(async () => importButton.click());

    expect(mockImportSelected).toHaveBeenCalledWith(
      { candidate_ids: ["codex:local-tool"] },
      expect.objectContaining({ headers: expect.any(Object) }),
      routeApi.fetch,
    );
    expect(view.container.querySelector(".plugin-external-import-surface")).toBeNull();
    expect(view.container.querySelector(".plugin-external-import-results")).not.toBeNull();
    expect(view.container.querySelector("h2")?.textContent).toBe("Import results");
    expect(view.container.textContent).toContain("Imported");
    expect(view.container.textContent).toContain("Dropped unsupported component.");
    expect(view.container.textContent).toContain("Failed");
    expect(view.container.textContent).toContain("Package changed after discovery.");
    expect(view.onCatalogChanged).toHaveBeenCalledTimes(1);

    const done = [...view.container.querySelectorAll<HTMLButtonElement>("button")]
      .find((button) => button.textContent === "Done");
    if (done === undefined) {
      throw new Error("PluginExternalImportPanel rendered no result Done button");
    }
    await act(async () => done.click());
    expect(view.onClose).toHaveBeenCalledTimes(1);

    await act(async () => view.root.unmount());
  });

  it("renders one heading, explicit status badges, and a kind badge per row", async () => {
    const view = renderPanel();
    await view.render();

    expect(view.container.querySelectorAll("h2")).toHaveLength(1);
    expect(view.container.querySelector("h2")?.textContent).toBe("Add plugins");
    expect(view.container.querySelector(".dialog-head .kicker")).toBeNull();

    const rows = [...view.container.querySelectorAll<HTMLElement>(".plugin-external-candidate-row")];
    const installedRow = rows.find((row) => row.textContent?.includes("local-tool"));
    expect(installedRow?.querySelector(".plugin-external-candidate-kind")?.textContent).toBe("Installed");
    expect(installedRow?.querySelector<HTMLInputElement>('input[type="checkbox"]')?.disabled).toBe(false);

    const alreadyImported = rows.find((row) => row.textContent?.includes("pdf"));
    expect(alreadyImported?.querySelector(".plugin-external-candidate-kind")?.textContent).toBe("Marketplace");
    expect(alreadyImported?.querySelector(".plugin-external-candidate-status")?.textContent)
      .toBe("Already imported");
    expect(alreadyImported?.querySelector<HTMLInputElement>('input[type="checkbox"]')?.disabled)
      .toBe(true);

    // Unsupported: visibly present with its own status, same non-selectable
    // treatment as already-imported/disabled, never the generic "Ready" a
    // non-exhaustive mapping would have silently fallen back to.
    const unsupported = rows.find((row) => row.textContent?.includes("legacy-tool"));
    expect(unsupported?.querySelector(".plugin-external-candidate-status")?.textContent)
      .toBe("Unsupported");
    expect(unsupported?.querySelector<HTMLInputElement>('input[type="checkbox"]')?.disabled)
      .toBe(true);

    // Checked at import: selectable, and no version until import reads it.
    const checked = rows.find((row) => row.textContent?.includes("linear"));
    expect(checked?.querySelector(".plugin-external-candidate-status")?.textContent)
      .toBe("Checked at import");
    expect(checked?.querySelector<HTMLInputElement>('input[type="checkbox"]')?.disabled)
      .toBe(false);
    expect(checked?.querySelector(".plugin-version")).toBeNull();

    await act(async () => view.root.unmount());
  });

  it("states why an entry cannot be imported on its row instead of a bare disabled checkbox", async () => {
    const view = renderPanel();
    await view.render();

    const rows = [...view.container.querySelectorAll<HTMLElement>(".plugin-external-candidate-row")];
    const unsupported = rows.find((row) => row.textContent?.includes("legacy-tool"));
    expect(unsupported?.querySelector<HTMLInputElement>('input[type="checkbox"]')?.disabled).toBe(true);
    expect(unsupported?.querySelector(".plugin-external-candidate-reason")?.textContent).not.toBe("");
    // A selectable row states no reason.
    const selectable = rows.find((row) => row.textContent?.includes("local-tool"));
    expect(selectable?.querySelector(".plugin-external-candidate-reason")).toBeNull();

    await act(async () => view.root.unmount());
  });

  it("opens a detail drawer from the row, not from its checkbox, and checks contents without importing", async () => {
    mockInspect.mockResolvedValue({
      version: "1.2.0",
      kept: [
        { kind: "skill", name: "lint" },
        { kind: "command", name: "review" },
        { kind: "mcp_server", name: "docs" },
      ],
      dropped: [{ kind: "agents", location: "agents/reviewer.md" }],
    });
    const view = renderPanel();
    await view.render();

    const row = [...view.container.querySelectorAll<HTMLElement>(".plugin-external-candidate-row")]
      .find((candidate) => candidate.textContent?.includes("linear"));
    const checkbox = row?.querySelector<HTMLInputElement>('input[type="checkbox"]');
    if (row === undefined || checkbox === null || checkbox === undefined) {
      throw new Error("the linear row did not render");
    }
    await act(async () => checkbox.click());
    expect(view.container.querySelector(".plugin-external-detail")).toBeNull();
    expect(checkbox.checked).toBe(true);

    const opener = row.querySelector<HTMLButtonElement>(".plugin-external-candidate-open");
    await act(async () => opener?.click());
    const drawer = view.container.querySelector<HTMLElement>(".plugin-external-detail");
    expect(drawer).not.toBeNull();
    expect(drawer?.textContent).toContain("Linear Team");
    expect(drawer?.textContent).toContain("plugins/linear");
    const links = [...(drawer?.querySelectorAll<HTMLAnchorElement>("a") ?? [])];
    expect(links.map((link) => link.getAttribute("href"))).toEqual([
      "https://linear.example/plugin",
      "https://github.com/openai/plugins",
    ]);
    expect(links.every((link) => link.target === "_blank" && link.rel.includes("noopener"))).toBe(true);

    const check = [...(drawer?.querySelectorAll<HTMLButtonElement>("button") ?? [])]
      .find((button) => button.textContent === "Check contents");
    await act(async () => check?.click());
    expect(mockInspect).toHaveBeenCalledWith(
      { candidate_id: "codex:linear" },
      undefined,
      routeApi.fetch,
    );
    const contents = view.container.querySelector(".plugin-external-contents");
    expect(contents?.querySelectorAll(".plugin-external-contents-kept li")).toHaveLength(3);
    expect(contents?.textContent).toContain("agents/reviewer.md");
    expect(mockImportSelected).not.toHaveBeenCalled();

    const back = [...(drawer?.querySelectorAll<HTMLButtonElement>("button") ?? [])]
      .find((button) => button.textContent === "Back to list");
    await act(async () => back?.click());
    expect(view.container.querySelector(".plugin-external-detail")).toBeNull();

    await act(async () => view.root.unmount());
  });

  it("offers no contents check for an unsupported entry and shows a failed check", async () => {
    mockInspect.mockRejectedValue(new ApiError(500, {
      kind: "problem",
      problem: { code: "internal", detail: null, message: "Reading failed.", request_id: "plugin-contents-1" },
    }));
    const view = renderPanel();
    await view.render();

    const open = (name: string) => [...view.container.querySelectorAll<HTMLElement>(".plugin-external-candidate-row")]
      .find((candidate) => candidate.textContent?.includes(name))
      ?.querySelector<HTMLButtonElement>(".plugin-external-candidate-open");
    await act(async () => open("legacy-tool")?.click());
    const buttonLabels = () => [...view.container.querySelectorAll<HTMLButtonElement>(".plugin-external-detail button")]
      .map((button) => button.textContent);
    expect(buttonLabels()).not.toContain("Check contents");
    expect(view.container.querySelector(".plugin-external-detail .plugin-external-candidate-reason")).not.toBeNull();

    await act(async () => open("local-tool")?.click());
    const check = [...view.container.querySelectorAll<HTMLButtonElement>(".plugin-external-detail button")]
      .find((button) => button.textContent === "Check contents");
    await act(async () => check?.click());
    expect(view.container.querySelector(".plugin-external-detail .plugin-external-error")).not.toBeNull();

    await act(async () => view.root.unmount());
  });

  it("shows a partial scan while a source is pending, then the complete scan", async () => {
    let releaseComplete: (view: unknown) => void = () => undefined;
    const completeScan = new Promise((resolve) => {
      releaseComplete = resolve;
    });
    const partialView = {
      sources: [
        { available: true, installed_count: 1, pending: true, source: "codex" },
        { available: false, installed_count: 0, pending: true, source: "claude_code" },
      ],
      candidates: [candidatesView.candidates[3]],
    };
    mockDiscoverCandidates.mockImplementation(
      async (params?: { partial?: boolean }) => (params?.partial === true ? partialView : completeScan),
    );
    const view = renderPanel();
    await view.render();

    const names = () => [...view.container.querySelectorAll(".plugin-external-candidate-row strong")]
      .map((element) => element.textContent);
    expect(names()).toEqual(["linear"]);
    expect(view.container.querySelector(".plugin-external-source-health")?.textContent)
      .toContain("Claude Code · scanning…");
    const checkbox = view.container.querySelector<HTMLInputElement>('input[type="checkbox"]');
    await act(async () => checkbox?.click());

    await act(async () => releaseComplete({
      ...candidatesView,
      candidates: candidatesView.candidates.map((candidate) => ({
        ...candidate,
        candidate_id: `${candidate.candidate_id}:complete`,
      })),
    }));

    expect(names()).toEqual(["local-tool", "pdf", "legacy-tool", "linear"]);
    expect(mockDiscoverCandidates).toHaveBeenCalledTimes(2);
    expect(mockDiscoverCandidates).toHaveBeenLastCalledWith(
      { kind: undefined, query: undefined, source: undefined },
      undefined,
      routeApi.fetch,
    );
    // The selection made on the partial scan carries to the complete one.
    expect(view.container.textContent).toContain("1 selected");

    await act(async () => view.root.unmount());
  });

  it("keeps the selection dialog open when the import request fails", async () => {
    mockImportSelected.mockRejectedValueOnce(
      new ApiError(500, {
        kind: "problem",
        problem: {
          code: "internal",
          detail: null,
          message: "Import request failed.",
          request_id: "plugin-import-request-1",
        },
      }),
    );
    const view = renderPanel();
    await view.render();

    const checkbox = view.container.querySelector<HTMLInputElement>('input[type="checkbox"]');
    if (checkbox === null) {
      throw new Error("PluginExternalImportPanel rendered no candidate checkbox");
    }
    await act(async () => checkbox.click());
    const importButton = view.container.querySelector<HTMLButtonElement>(
      ".dialog-actions button.btn--primary",
    );
    if (importButton === null) {
      throw new Error("PluginExternalImportPanel rendered no selected import button");
    }
    await act(async () => importButton.click());

    expect(view.container.querySelector(".plugin-external-import-surface")).not.toBeNull();
    expect(view.container.querySelector(".plugin-external-import-results")).toBeNull();
    expect(view.container.textContent).toContain("Import request failed.");
    expect(view.container.querySelectorAll(".failure-note")).toHaveLength(1);
    expect(view.container.querySelectorAll(".failure-note__request-id")).toHaveLength(1);
    expect(view.container.textContent?.match(/plugin-import-request-1/g)).toHaveLength(1);
    expect(view.onError).toHaveBeenCalledExactlyOnceWith(null);
    expect(view.onClose).not.toHaveBeenCalled();

    await act(async () => view.root.unmount());
  });

  it("accepts one ZIP through the native file picker and reuses package admission", async () => {
    const view = renderPanel();
    await view.render();

    const uploadTab = [...view.container.querySelectorAll<HTMLButtonElement>("button")]
      .find((button) => button.textContent === "Upload ZIP");
    if (uploadTab === undefined) {
      throw new Error("PluginExternalImportPanel rendered no ZIP tab");
    }
    await act(async () => uploadTab.click());
    const input = view.container.querySelector<HTMLInputElement>('input[type="file"]');
    if (input === null) {
      throw new Error("PluginExternalImportPanel rendered no ZIP picker");
    }
    const file = new File(["zip-bytes"], "zip-tool-1.0.0.zip", { type: "application/zip" });
    Object.defineProperty(input, "files", { configurable: true, value: [file] });
    await act(async () => input.dispatchEvent(new Event("change", { bubbles: true })));

    const importButton = [...view.container.querySelectorAll<HTMLButtonElement>("button")]
      .find((button) => button.textContent === "Import ZIP");
    if (importButton === undefined) {
      throw new Error("PluginExternalImportPanel rendered no ZIP import button");
    }
    await act(async () => importButton.click());

    expect(mockAdmitPackage).toHaveBeenCalledWith(
      { file },
      expect.objectContaining({ headers: expect.any(Object) }),
      routeApi.fetch,
    );
    expect(view.container.querySelector(".plugin-external-import-surface")).toBeNull();
    expect(view.container.querySelector(".plugin-external-import-results")).not.toBeNull();
    expect(view.container.textContent).toContain("zip-tool");
    expect(view.container.textContent).toContain("Imported");

    await act(async () => view.root.unmount());
  });

  it("keeps a rejected ZIP admission in the dialog only", async () => {
    mockAdmitPackage.mockRejectedValueOnce(
      new ApiError(500, {
        kind: "problem",
        problem: {
          code: "internal",
          detail: null,
          message: "ZIP admission failed.",
          request_id: "plugin-zip-request-1",
        },
      }),
    );
    const view = renderPanel();
    await view.render();

    const uploadTab = [...view.container.querySelectorAll<HTMLButtonElement>("button")]
      .find((button) => button.textContent === "Upload ZIP");
    if (uploadTab === undefined) {
      throw new Error("PluginExternalImportPanel rendered no ZIP tab");
    }
    await act(async () => uploadTab.click());
    const input = view.container.querySelector<HTMLInputElement>('input[type="file"]');
    if (input === null) {
      throw new Error("PluginExternalImportPanel rendered no ZIP picker");
    }
    const file = new File(["zip-bytes"], "zip-tool-1.0.0.zip", { type: "application/zip" });
    Object.defineProperty(input, "files", { configurable: true, value: [file] });
    await act(async () => input.dispatchEvent(new Event("change", { bubbles: true })));

    const importButton = [...view.container.querySelectorAll<HTMLButtonElement>("button")]
      .find((button) => button.textContent === "Import ZIP");
    if (importButton === undefined) {
      throw new Error("PluginExternalImportPanel rendered no ZIP import button");
    }
    await act(async () => importButton.click());

    expect(view.container.querySelector(".plugin-external-import-surface")).not.toBeNull();
    expect(view.container.querySelectorAll(".failure-note")).toHaveLength(1);
    expect(view.container.querySelectorAll(".failure-note__request-id")).toHaveLength(1);
    expect(view.container.textContent?.match(/plugin-zip-request-1/g)).toHaveLength(1);
    expect(view.onError).toHaveBeenCalledExactlyOnceWith(null);

    await act(async () => view.root.unmount());
  });

  it("filters through the shared Select rather than a native picker, and clears search with a click", async () => {
    const view = renderPanel();
    await view.render();

    // Bug closure: this list used to be a raw `<select>`, a system menu that
    // read as a different control from every other picker in the app.
    expect(view.container.querySelector("select")).toBeNull();
    const sourceTrigger = view.container.querySelector('[aria-haspopup="listbox"]');
    expect(sourceTrigger).not.toBeNull();

    const searchInput = view.container.querySelector<HTMLInputElement>(
      ".plugin-external-list-tools input[type=search]",
    );
    if (searchInput === null) {
      throw new Error("PluginExternalImportPanel rendered no search input");
    }
    expect(view.container.querySelector(".search-field-clear")).toBeNull();
    const descriptor = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value");
    await act(async () => {
      descriptor?.set?.call(searchInput, "pdf");
      searchInput.dispatchEvent(new Event("input", { bubbles: true }));
    });
    // The debounced search renders on its own timer, outside any act scope.
    await vi.waitFor(() => {
      expect(view.container.textContent).toContain("pdf");
      expect(view.container.textContent).not.toContain("local-tool");
    }, untilObserved);

    const clearButton = view.container.querySelector<HTMLButtonElement>(".search-field-clear");
    if (clearButton === null) {
      throw new Error("PluginExternalImportPanel rendered no clear affordance for a non-empty search");
    }
    await act(async () => {
      clearButton.click();
    });
    expect(searchInput.value).toBe("");
    await vi.waitFor(() => expect(view.container.textContent).toContain("local-tool"), untilObserved);

    await act(async () => view.root.unmount());
  });

  it("debounces the search box instead of firing one server request per keystroke", async () => {
    const view = renderPanel();
    await view.render();
    mockDiscoverCandidates.mockClear();

    const searchInput = view.container.querySelector<HTMLInputElement>(
      ".plugin-external-list-tools input[type=search]",
    );
    if (searchInput === null) {
      throw new Error("PluginExternalImportPanel rendered no search input");
    }
    const descriptor = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value");
    for (const partial of ["p", "pd", "pdf"]) {
      await act(async () => {
        descriptor?.set?.call(searchInput, partial);
        searchInput.dispatchEvent(new Event("input", { bubbles: true }));
      });
    }
    // Still inside the debounce window: no request fired for any keystroke yet.
    expect(mockDiscoverCandidates).not.toHaveBeenCalled();

    // One request for the settled value, carrying the server-side query
    // filter -- not a second, client-side re-filtering of an unfiltered list.
    await vi.waitFor(() => expect(mockDiscoverCandidates).toHaveBeenCalledExactlyOnceWith(
      { kind: undefined, partial: true, query: "pdf", source: undefined },
      undefined,
      routeApi.fetch,
    ), untilObserved);

    await act(async () => view.root.unmount());
  });

  it("sends the selected source and kind filters to the server", async () => {
    const view = renderPanel();
    await view.render();
    mockDiscoverCandidates.mockClear();

    const triggers = [...view.container.querySelectorAll<HTMLButtonElement>('[aria-haspopup="listbox"]')];
    const [sourceTrigger, kindTrigger] = triggers;
    if (sourceTrigger === undefined || kindTrigger === undefined) {
      throw new Error("PluginExternalImportPanel rendered fewer than two filter triggers");
    }

    await act(async () => {
      sourceTrigger.dispatchEvent(new MouseEvent("click", { bubbles: true }));
    });
    const codexOption = [...document.querySelectorAll<HTMLElement>('[role="option"]')]
      .find((option) => option.textContent === "Codex");
    if (codexOption === undefined) {
      throw new Error("Source filter rendered no Codex option");
    }
    await act(async () => {
      codexOption.dispatchEvent(new MouseEvent("mousedown", { bubbles: true }));
      codexOption.dispatchEvent(new MouseEvent("click", { bubbles: true }));
    });
    expect(mockDiscoverCandidates).toHaveBeenLastCalledWith(
      { kind: undefined, partial: true, query: undefined, source: "codex" },
      undefined,
      routeApi.fetch,
    );

    await act(async () => {
      kindTrigger.dispatchEvent(new MouseEvent("click", { bubbles: true }));
    });
    const installedOption = [...document.querySelectorAll<HTMLElement>('[role="option"]')]
      .find((option) => option.textContent === "Installed");
    if (installedOption === undefined) {
      throw new Error("Kind filter rendered no Installed option");
    }
    await act(async () => {
      installedOption.dispatchEvent(new MouseEvent("mousedown", { bubbles: true }));
      installedOption.dispatchEvent(new MouseEvent("click", { bubbles: true }));
    });
    expect(mockDiscoverCandidates).toHaveBeenLastCalledWith(
      { kind: "installed", partial: true, query: undefined, source: "codex" },
      undefined,
      routeApi.fetch,
    );

    await act(async () => view.root.unmount());
  });
});
