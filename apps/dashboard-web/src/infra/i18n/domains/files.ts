// UI copy for the files domain. Keep keys grouped by component/section; values are
// plain strings with {param} placeholders (no concatenation) — see infra/i18n/t.ts.
export const files = {
  tree: {
    folderPath: "Folder path",
    name: "Name",
    size: "Size",
    modified: "Modified",
    loading: "Loading files",
    empty: "This folder is empty",
    emptyBody: "Files saved here appear in this list.",
    error: "Failed to list files.",
  },
  directoryBrowser: {
    browserHome: "Backend home",
    browserPathLabel: "Directory path — type or paste one and press Enter",
    browserPathSuggestions: "Matching directories",
    browserParent: "Open parent directory",
    browserLoading: "Loading backend directories",
    browserEmpty: "This directory has no child directories.",
    browserNoSelection: "No directory selected",
    browserSelection: "Selected: {value}",
  },
  content: {
    loading: "Loading file preview",
    loadError: "Failed to load file.",
    linkUnavailable: "This linked page is not included in the file preview. You can download the original file.",
    reading: "Reading",
  },
} as const;
