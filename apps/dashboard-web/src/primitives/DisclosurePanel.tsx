import { useRef, type ReactNode } from "react";
import { DisclosureCaret } from "@/primitives/DisclosureCaret";
import { useScrollAnchor } from "@/primitives/scrollAnchor";

/** Native disclosure keeps its open state and participates in find-in-page. */
export function DisclosurePanel({
  caret = true,
  children,
  className,
  defaultOpen = false,
  id,
  panelRef,
  summary,
  summaryClassName,
}: {
  /**
   * Whether this region can be closed at all. `false` renders a static
   * summary row and an always-visible body with no caret and no native
   * `<details>` toggle — for a region that has nothing to disclose, where a
   * control implying otherwise would not respond to input.
   */
  caret?: boolean;
  children: ReactNode;
  className?: string;
  /**
   * Whether the region starts open. Uncontrolled: the browser owns the state
   * from the first render on, so changing this later does not close a region
   * the reader opened.
  */
  defaultOpen?: boolean;
  id?: string;
  /**
   * The outer `<details>` (or, with `caret={false}`, `<div>`) element, for a
   * caller that needs to read the rendered body rather than only the props
   * that built it — e.g. measuring whether `children` produced any content.
   * The element's first child is always the summary row.
   */
  panelRef?: (node: HTMLElement | null) => void;
  summary: ReactNode;
  summaryClassName?: string;
}) {
  const initiallyOpen = useRef(defaultOpen);
  const summaryRef = useRef<HTMLElement | null>(null);
  // Captured just before the browser's native toggle changes the body's
  // height and restored once it has: otherwise a body collapsing below the
  // reader's current scroll position shrinks the container out from under it
  // and the browser clamps the scroll position back, bouncing the row the
  // reader was looking at. See scrollAnchor.ts for the shared math.
  const scrollAnchor = useScrollAnchor();

  const summaryClass = summaryClassName
    ? `perdura-disclosure-summary ${summaryClassName}`
    : "perdura-disclosure-summary";

  if (!caret) {
    return (
      <div className={className} id={id} ref={panelRef}>
        <div className={summaryClass}>{summary}</div>
        {children}
      </div>
    );
  }

  return (
    <details
      className={["perdura-disclosure", className].filter(Boolean).join(" ")}
      id={id}
      onToggle={() => {
        scrollAnchor.restore(summaryRef.current);
      }}
      open={initiallyOpen.current}
      ref={panelRef}
    >
      <summary
        className={summaryClass}
        onClick={() => scrollAnchor.capture(summaryRef.current)}
        ref={summaryRef}
      >
        {summary}
        <DisclosureCaret chevron />
      </summary>
      {children}
    </details>
  );
}
