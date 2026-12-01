import { Grid, Inline } from "@/primitives/StyleUtilities";
import { useRef, useState } from "react";
import { Question } from "@phosphor-icons/react";
import { t } from "@/infra/i18n/t";
import type { TermKey } from "@/infra/i18n/domains/terms";
import { AnchoredPopover } from "@/primitives/popover/AnchoredPopover";
import { Button } from "@/primitives/Button";
import { tooltip } from "@/primitives/tooltip";

export type { TermKey };

// "work_item" -> "Work item". The visible word is derived from the term
// table's own key rather than a second authored string, so introducing a term
// never gives it a second name.
function humanizeTermKey(term: TermKey): string {
  const spaced = term.replace(/_/g, " ");
  return spaced.charAt(0).toUpperCase() + spaced.slice(1);
}

// The one authored sentence for `term`, resolved through the shared catalog
// resolver rather than a direct property read — same mechanism every other
// piece of UI copy in the dashboard goes through (infra/i18n/t.ts).
function sentenceFor(term: TermKey): string {
  return t(`terms.${term}`);
}

export type TermProps = {
  term: TermKey;

};

/**
 * Single authority for introducing a domain word to the reader. Every
 * instance renders the bare word (derived from the term table's own key) plus
 * a permanent `?` affordance beside it. The word never carries its
 * explanation on the page: the one authored sentence for `term` (the term
 * table, `infra/i18n/domains/terms.ts`, resolved through `t()`) lives only in
 * the `?`'s hover/focus tooltip, reached by a pull, never pushed onto the
 * reader. No site chooses whether it shows the sentence; every site looks the
 * same, so a term never has to compete for room with the content around it.
 */
export function Term({ term }: TermProps) {
  const sentence = sentenceFor(term);
  const label = humanizeTermKey(term);

  return (
    <span className="perdura-term" data-term={term}>
      <span className="perdura-term-word">{label}</span>
      <Button className="perdura-term-help" variant="icon" {...tooltip(sentence)}>
        <span aria-hidden="true">
          <Question size={12} weight="bold" />
        </span>
      </Button>
    </span>
  );
}

export type TermGlossaryProps = {
  /** The affordance's own accessible name — it is a permanent, discoverable
      control in its own right, not a hover-only target, so it carries a name
      independent of any one term's sentence. */
  ariaLabel: string;
  /** Every term this surface introduces, in the order they should read. */
  terms: readonly TermKey[];
};

/**
 * The one term-help affordance for a surface that introduces more than one
 * term at once. Where separate `Term`s would each render their own bare word
 * plus a permanent `?`, `TermGlossary` renders a single `?` and, on
 * activation, a popover listing every term's word and its one authored
 * sentence — read through the exact same `sentenceFor`/`humanizeTermKey` pair
 * `Term` above reads, never a second-authored copy. `Term` itself is
 * untouched: this is a sibling export in the same module, sharing its module-
 * private resolvers rather than replacing anything about its shape.
 *
 * Placement, portaling, and outside-press/Escape dismissal all come from the
 * shared `AnchoredPopover` primitive; this component adds no dismissal
 * handling of its own.
 */
export function TermGlossary({ ariaLabel, terms }: TermGlossaryProps) {
  const anchorRef = useRef<HTMLButtonElement | null>(null);
  const [open, setOpen] = useState(false);

  return (
    <Inline as="span" className="perdura-term-glossary">
      <Button
        aria-expanded={open}
        aria-label={ariaLabel}
        className="perdura-term-help"
        onClick={() => setOpen((current) => !current)}
        ref={anchorRef}
        variant="icon"
      >
        <span aria-hidden="true">
          <Question size={12} weight="bold" />
        </span>
      </Button>
      <AnchoredPopover
        anchorRef={anchorRef}
        aria-label={ariaLabel}
        className="perdura-term-glossary-panel"
        matchAnchorWidth={false}
        onDismiss={() => setOpen(false)}
        open={open}
        placement="bottom-end"
        role="dialog"
      >
        <Grid as="dl" columns="implicit" gap="normal" className="perdura-term-glossary-list">
          {terms.map((term) => (
            <div key={term}>
              <dt>{humanizeTermKey(term)}</dt>
              <dd>{sentenceFor(term)}</dd>
            </div>
          ))}
        </Grid>
      </AnchoredPopover>
    </Inline>
  );
}
