import { useRef, type ReactNode } from "react";
import { DisclosureCaret } from "@/primitives/DisclosureCaret";
import { useScrollAnchor } from "@/primitives/scrollAnchor";

/** Native disclosure keeps its open state and participates in find-in-page. */
export function DisclosurePanel({
  children,
  className,
  defaultOpen = false,
  summary,
  summaryClassName,
}: {
  children: ReactNode;
  className?: string;
  /**
   * Whether the region starts open. Uncontrolled: the browser owns the state
   * from the first render on, so changing this later does not close a region
   * the reader opened.
  */
  defaultOpen?: boolean;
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

  return (
    <details
      className={["perdura-disclosure", className].filter(Boolean).join(" ")}
      onToggle={() => {
        scrollAnchor.restore(summaryRef.current);
      }}
      open={initiallyOpen.current}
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
