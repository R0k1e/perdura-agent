import { AppDialog } from "@/primitives/dialog/AppDialog";
import { useEffect, useRef, useState, type ReactNode } from "react";
import { MagnifyingGlass } from "@phosphor-icons/react";
import { SearchField } from "@/primitives/SearchField";
import { SurfaceEmptyState } from "@/primitives/SurfaceEmptyState";
import { t } from "@/infra/i18n/t";

export function PersonalSearch({ query, onSearch, children, open, onClose }: {
  query: string;
  open: boolean;
  onClose: () => void;
  onSearch: (query: string) => void;
  children: ReactNode;
}) {
  const [draft, setDraft] = useState(query);
  const resultsRef = useRef<HTMLDivElement>(null);
  const inputRef = useRef<HTMLInputElement>(null);
  useEffect(() => { if (query !== "") setDraft(query); }, [query]);
  return <AppDialog initialFocusRef={inputRef} className="personal-search" bodyClassName="personal-search-results-region" heightTier="document" open={open} showHeaderClose={false} onClose={onClose} title={t("personal.navigation.search")} headerContent={
    <SearchField inputRef={inputRef} ariaLabel={t("personal.searchPlaceholder")} placeholder={t("personal.searchPlaceholder")} value={draft} onKeyDown={(event) => { if (event.key === "ArrowDown") { const first = resultsRef.current?.querySelector<HTMLButtonElement>("button"); if (first !== null && first !== undefined) { event.preventDefault(); first.focus(); } } }} onChange={(event) => setDraft(event.currentTarget.value)} onSubmit={() => onSearch(draft.trim())} />
  }>
    <div ref={resultsRef} onKeyDown={(event) => {
      if (event.key !== "ArrowDown" && event.key !== "ArrowUp") return;
      const buttons = [...(resultsRef.current?.querySelectorAll<HTMLButtonElement>("button") ?? [])];
      const current = buttons.findIndex((button) => button === document.activeElement);
      if (current < 0) return;
      event.preventDefault();
      if (event.key === "ArrowUp" && current === 0) inputRef.current?.focus();
      else buttons[(current + (event.key === "ArrowDown" ? 1 : -1)) % buttons.length]?.focus();
    }}>{query === "" ? <SurfaceEmptyState icon={<MagnifyingGlass size={24} aria-hidden="true" />} title={t("personal.searchPrompt")} body={t("personal.searchPromptBody")} /> : children}</div>
  </AppDialog>;
}
