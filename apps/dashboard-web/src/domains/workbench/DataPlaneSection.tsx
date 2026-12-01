import { Grid, Text } from "@/primitives/StyleUtilities";
import { useCallback, useRef, useState, type ReactNode } from "react";
import { DisclosurePanel } from "@/primitives/DisclosurePanel";
import { ProductSectionHeading } from "@/shell/ProductPage";
import { t } from "@/infra/i18n/t";

// `.status-note` (primitives.css) is the Dashboard's one muted-explanation
// style — reused rather than a bespoke class, and doubling as the marker the
// measurement below uses to tell its own injected note apart from
// `children`'s own content, so the note is never counted as a reason to show
// itself again.
const EMPTY_NOTE_CLASS = "status-note";

/**
 * Single authority for a Data Plane section's heading. Every section — the
 * live namespace's Functions, Work, Handles and Variables, alike — owns
 * exactly one: the disclosure's own summary, carrying the title together with
 * whatever the section measures (`size`) and counts (`count`). Nothing nested
 * inside `children` renders a second one; a region that used to (WorkPlanGraph,
 * HandleRail, the Function and Variable lists) reports its count and size up
 * here instead.
 *
 * `children` is measured after it mounts: a section whose rendered body holds
 * no content is presented without a caret and without the native `<details>`
 * toggle, since a control that discloses nothing does not visibly respond to
 * a click. What ran with no result still gets an explanation in the same
 * place the caret used to be, rather than an empty, unexplained row.
 */
export function DataPlaneSection({
  children,
  count = null,
  defaultOpen = true,
  sectionIndex,
  selected,
  size,
  title,
}: {
  children: ReactNode;
  /** How many rows this section holds. Absent where nothing is counted. */
  count?: ReactNode;
  defaultOpen?: boolean;
  sectionIndex: number | null;
  selected: boolean;
  /** What this section costs the recorded prompt. Absent where the assembly
   * carried no section of this kind. */
  size?: ReactNode;
  title: ReactNode;
}) {
  // Optimistic default: most sections hold rows, so the caret is present from
  // the first paint and only drops once measurement finds an empty body —
  // this avoids a caret flash for the common, non-empty case.
  const [hasContent, setHasContent] = useState(true);
  const observerRef = useRef<MutationObserver | null>(null);

  const panelRef = useCallback((node: HTMLElement | null) => {
    observerRef.current?.disconnect();
    observerRef.current = null;
    if (node === null) {
      return;
    }
    const measure = () => {
      // Every child but the summary row (always first) and this section's
      // own empty-note (identified by class, never by position) is
      // `children`'s own rendered output.
      const bodyElements = Array.from(node.children)
        .slice(1)
        .filter((element) => !element.classList.contains(EMPTY_NOTE_CLASS));
      const rendered = bodyElements.some(
        (element) =>
          (element.textContent ?? "").trim().length > 0 ||
          element.querySelector("svg, img") !== null,
      );
      setHasContent((current) => (current === rendered ? current : rendered));
    };
    measure();
    const observer = new MutationObserver(measure);
    observer.observe(node, { childList: true, characterData: true, subtree: true });
    observerRef.current = observer;
  }, []);

  return (
    <Grid as="section" columns="implicit" gap="tight"
      className="data-plane-region"
      data-data-plane-section-index={sectionIndex ?? undefined}
      data-selected={selected ? "true" : undefined}
    >
      <DisclosurePanel
        caret={hasContent}
        className="data-plane-section-fold"
        defaultOpen={defaultOpen}
        panelRef={panelRef}
        summary={
          <ProductSectionHeading level={3} title={title} metadata={count} actions={size === undefined ? undefined : <Text role="metadata" className="data-plane-section-size">{size}</Text>} />
        }
        summaryClassName="data-plane-section-fold-head"
      >
        {children}
        {hasContent ? null : (
          <p className={EMPTY_NOTE_CLASS}>{t("workbench.dataPlane.sectionEmptyNote")}</p>
        )}
      </DisclosurePanel>
    </Grid>
  );
}
