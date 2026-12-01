import { Question } from "@phosphor-icons/react";
import { Button } from "@/primitives/Button";
import { tooltip } from "@/primitives/tooltip";

/**
 * Single authority for the small "?" beside a heading or label. The explanation
 * lives only in its tooltip, reached by hover or focus, so the page keeps what a
 * person needs in order to act and nothing more. No mark without text.
 */
export function HelpMark({ className, text }: { className?: string; text: string | null | undefined }) {
  if (text === null || text === undefined || text.length === 0) {
    return null;
  }
  return (
    <Button className={className === undefined ? "perdura-term-help" : `perdura-term-help ${className}`} variant="icon" {...tooltip(text)}>
      <span aria-hidden="true"><Question size={12} weight="bold" /></span>
    </Button>
  );
}
