import { Grid, Row, Text } from "@/primitives/StyleUtilities";
import { useEffect, useId, useMemo, useState } from "react";
import { ArrowUp, FolderSimple } from "@phosphor-icons/react";
import { Button } from "@/primitives/Button";
import { nextSelectIndex } from "@/primitives/Select";
import { t } from "@/infra/i18n/t";
import { FailureNote } from "@/infra/platform/failurePresentation";
import type { ApiClient } from "@/infra/platform/apiClient";
import { useBackendDirectoryLevelQuery } from "./backendDirectoryQueries";

type DirectoryEntry = { name: string; path: string };

type BackendDirectoryPickerProps = {
  initialPath: string | null;
  open: boolean;
  onSelectionChange: (source: string | null) => void;
  api: ApiClient | null;
  connectionId: string;
};

function optionDomId(listboxId: string, index: number): string {
  return `${listboxId}-option-${index}`;
}

// Matching children of the listing already fetched for `current`. A typed
// prefix that is not under that listing cannot be completed from it.
function matchingChildDirectories(
  enteredPath: string,
  current: string | null,
  directories: readonly DirectoryEntry[],
): readonly DirectoryEntry[] {
  if (current === null || directories.length === 0) {
    return [];
  }
  if (enteredPath === current) {
    return [];
  }
  const currentPrefix = current.endsWith("/") ? current : `${current}/`;
  if (enteredPath.startsWith(currentPrefix)) {
    const remainder = enteredPath.slice(currentPrefix.length);
    if (remainder.includes("/")) {
      return [];
    }
    return directories.filter((directory) => directory.name.startsWith(remainder));
  }
  if (!enteredPath.includes("/")) {
    return directories.filter((directory) => directory.name.startsWith(enteredPath));
  }
  return [];
}

export function BackendDirectoryPicker({
  initialPath,
  open,
  onSelectionChange,
  api,
  connectionId,
}: BackendDirectoryPickerProps) {
  const [path, setPath] = useState<string | null>(initialPath);
  // What the location bar shows: the resolved directory while the reader is
  // reading, whatever the reader wrote once they start writing. The two are
  // one field because naming a directory and being shown one are the same act.
  const [enteredPath, setEnteredPath] = useState<string>(initialPath ?? "");
  const [activeIndex, setActiveIndex] = useState(0);
  const [suggestionsDismissed, setSuggestionsDismissed] = useState(false);
  const listboxId = useId();
  const levelQuery = useBackendDirectoryLevelQuery(api, connectionId, path, open);
  const level = levelQuery.data ?? null;
  const resolvedPath = level?.current ?? null;
  const suggestions = useMemo(
    () =>
      matchingChildDirectories(
        enteredPath,
        resolvedPath,
        level?.directories ?? [],
      ),
    [enteredPath, resolvedPath, level?.directories],
  );
  const visibleSuggestions = suggestionsDismissed ? [] : suggestions;
  const suggestionsOpen = visibleSuggestions.length > 0;

  // Keyed on the resolved path, not on the query result object: a selection is
  // a path, and the same path read again is not a new selection. A caller that
  // re-renders while this picker is open — a form whose own field is being
  // typed into — therefore receives nothing to write back over.
  useEffect(() => {
    onSelectionChange(resolvedPath);
  }, [resolvedPath, onSelectionChange]);

  // A path the backend refused resolves to nothing, and what the reader wrote
  // stays where they wrote it: correcting a rejected path is their edit to make.
  useEffect(() => {
    if (resolvedPath !== null) {
      enterPath(resolvedPath);
    }
  }, [resolvedPath]);

  // A new entry restarts suggestion navigation. This happens in the event that
  // writes the entry, not in an effect reacting to it: an effect would queue one
  // more synchronous render per keystroke, and a burst of keystrokes then
  // exceeds React's nested-update limit.
  function enterPath(next: string) {
    setEnteredPath(next);
    setActiveIndex(0);
    setSuggestionsDismissed(false);
  }

  function openDirectory(next: string | null) {
    onSelectionChange(null);
    setPath(next);
    setSuggestionsDismissed(true);
  }

  function openEnteredPath() {
    const entered = enteredPath.trim();
    openDirectory(entered === "" ? null : entered);
  }

  function acceptDirectory(directory: DirectoryEntry) {
    enterPath(directory.path);
    openDirectory(directory.path);
  }

  return (
    <Grid columns="single" gap="tight" className="backend-directory-picker">
      <Grid columns="implicit" gap="tight" className="backend-directory-picker__location">
        <Button
          aria-label={t("files.directoryBrowser.browserParent")}
          disabled={level?.parent == null}
          onClick={() => {
            if (level?.parent != null) {
              openDirectory(level.parent);
            }
          }}
          variant="icon"
        >
          <ArrowUp aria-hidden="true" size={16} />
        </Button>
        <Grid columns="single" gap="tight" className="backend-directory-picker__path-field">
          <input
            aria-activedescendant={
              suggestionsOpen ? optionDomId(listboxId, activeIndex) : undefined
            }
            aria-autocomplete="list"
            aria-controls={listboxId}
            aria-expanded={suggestionsOpen}
            aria-label={t("files.directoryBrowser.browserPathLabel")}
            autoComplete="off"
            className="field backend-directory-picker__path"
            onChange={(event) => enterPath(event.currentTarget.value)}
            onKeyDown={(event) => {
              if (suggestionsOpen) {
                const nextIndex = nextSelectIndex(
                  event.key,
                  activeIndex,
                  visibleSuggestions.length,
                );
                if (nextIndex !== null) {
                  event.preventDefault();
                  setActiveIndex(nextIndex);
                  return;
                }
                if (event.key === "Escape") {
                  event.preventDefault();
                  setSuggestionsDismissed(true);
                  return;
                }
                if (event.key === "Tab" || event.key === "Enter") {
                  const selected = visibleSuggestions[activeIndex];
                  if (selected !== undefined) {
                    event.preventDefault();
                    acceptDirectory(selected);
                    return;
                  }
                }
              }
              if (event.key === "Enter") {
                event.preventDefault();
                openEnteredPath();
              }
            }}
            placeholder={t("files.directoryBrowser.browserHome")}
            role="combobox"
            spellCheck={false}
            value={enteredPath}
          />
          {suggestionsOpen ? (
            <ul
              aria-label={t("files.directoryBrowser.browserPathSuggestions")}
              className="backend-directory-picker__suggestions"
              id={listboxId}
              role="listbox"
            >
              {visibleSuggestions.map((directory, index) => (
                <Row as="li" align="center" gap="tight"
                  aria-selected={index === activeIndex}
                  className="backend-directory-picker__suggestion"
                  id={optionDomId(listboxId, index)}
                  key={directory.path}
                  onMouseDown={(event) => {
                    event.preventDefault();
                    acceptDirectory(directory);
                  }}
                  role="option"
                >
                  <FolderSimple aria-hidden="true" size={16} />
                  <span>{directory.name}</span>
                </Row>
              ))}
            </ul>
          ) : null}
        </Grid>
      </Grid>

      <div className="backend-directory-picker__body">
        {levelQuery.isLoading ? (
          <Grid columns="implicit" gap="tight"
            aria-label={t("files.directoryBrowser.browserLoading")}
            className="backend-directory-picker__loading"
            role="status"
          >
            {Array.from({ length: 5 }, (_, index) => (
              <span
                aria-hidden="true"
                className="backend-directory-picker__skeleton"
                key={index}
              />
            ))}
          </Grid>
        ) : levelQuery.isError ? (
          <FailureNote
            className="backend-directory-picker__error"
            failure={levelQuery.error}
          />
        ) : level !== null && level.directories.length === 0 ? (
          <p className="backend-directory-picker__empty">
            {t("files.directoryBrowser.browserEmpty")}
          </p>
        ) : (
          <Grid columns="single" gap="0" className="backend-directory-picker__directories">
            {level?.directories.map((directory) => (
              <Button
                className="backend-directory-picker__directory"
                key={directory.path}
                onClick={() => openDirectory(directory.path)}
                variant="row"
              >
                <FolderSimple aria-hidden="true" size={18} />
                <span>{directory.name}</span>
              </Button>
            ))}
          </Grid>
        )}
      </div>
      <Text as="p" role="metadata" className="backend-directory-picker__selection">
        {t("files.directoryBrowser.browserSelection", {
          value: resolvedPath ?? t("files.directoryBrowser.browserNoSelection"),
        })}
      </Text>
    </Grid>
  );
}
