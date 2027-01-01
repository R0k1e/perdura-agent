import { Grid, Row } from "@/primitives/StyleUtilities";
import type { ReactNode } from "react";
import { DisclosurePanel } from "@/primitives/DisclosurePanel";
import { t } from "@/infra/i18n/t";

export type OptionalNote = {
  label?: string;
  onChange: (value: string) => void;
  placeholder?: string;
  value: string;
};

export function InteractionActions({ children, note }: { children: ReactNode; note?: OptionalNote }) {
  const actions = <Row align="center" gap="normal" className="agent-ask-actions">{children}</Row>;
  if (note === undefined) return actions;

  const custom = note.label !== undefined;
  const label = note.label ?? t("chat.interactionCards.addNote");
  const input = <textarea
    aria-label={label}
    className="field field--area agent-ask-comment-input"
    onChange={(event) => note.onChange(event.currentTarget.value)}
    placeholder={note.placeholder || note.label || t("chat.interactionCards.commentPlaceholderDefault")}
    rows={2}
    value={note.value}
  />;

  return <>
    <DisclosurePanel className={custom ? "interaction-note--choice" : undefined} defaultOpen={note.value !== ""} summary={label}>
      {custom ? <>{input}{actions}</> : <Grid as="label" columns="implicit" gap="tight" className="field-block">{input}</Grid>}
    </DisclosurePanel>
    {custom ? <div className="interaction-choice-actions">{actions}</div> : actions}
  </>;
}

/** The comment an interaction response carries: the trimmed text when the request takes one, otherwise empty. */
export function interactionCommentToSend(allowComment: boolean, text: string): string {
  return allowComment ? text.trim() : "";
}
