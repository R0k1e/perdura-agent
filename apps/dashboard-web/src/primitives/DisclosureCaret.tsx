import { Inline } from "@/primitives/StyleUtilities";
import { CaretRight } from "@phosphor-icons/react";
export function DisclosureCaret({ open = false, chevron = false }: { open?: boolean; chevron?: boolean }) {
  return <Inline as="span" align="center" justify="center" aria-hidden="true" className={`perdura-disclosure-caret${open ? " is-open" : ""}`}><CaretRight size={chevron ? 16 : 12} weight={chevron ? "regular" : "fill"} /></Inline>;
}
