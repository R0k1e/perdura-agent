import { Grid, Row } from "@/primitives/StyleUtilities";
import { useEffect, useId, useLayoutEffect, useRef, useState, type RefObject } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import type { ContextTarget } from "@/app/contextTarget";
import { dashboardContextMetadataPatch } from "@/generated/ui/client";
import type { DashboardContextMetadataPatchRequest, DashboardContextDetailViewOutput } from "@/generated/ui/schemas";
import type { ApiClient } from "@/infra/platform/apiClient";
import { ApiError } from "@/infra/platform/apiError";
import { takesMessages } from "@/infra/platform/agentOpenness";
import { createMutationIntent, mutationRequestOptions, type MutationIntent } from "@/infra/platform/mutationIntent";
import { FailureNote } from "@/infra/platform/failurePresentation";
import { queryKeys } from "@/infra/query/keys";
import { t } from "@/infra/i18n/t";
import { TextField } from "@/primitives/TextField";
import { Button } from "@/primitives/Button";
import { AppDialog } from "@/primitives/dialog/AppDialog";

const FIELD_LABEL = { title: "personal.workTitle", workItem: "personal.receipt.workItem", instructions: "personal.workInstructions" } as const;
const EXPAND_LABEL = {
  title: { open: "primitives.clampedBlock.showAll", close: "primitives.clampedBlock.showLess" },
  workItem: { open: "personal.showFullWorkItem", close: "personal.showLessWorkItem" },
  instructions: { open: "personal.showFullInstructions", close: "personal.showLessInstructions" },
} as const;

/** A title, a WorkItem or a Context's instructions where it is read, clamped with a way to read all of it. */
export function WorkMetadataText({ text, field, heading = false }: { text: string; field: "title" | "workItem" | "instructions"; heading?: boolean }) {
  const [expanded, setExpanded] = useState(false);
  const [overflows, setOverflows] = useState(false);
  const copy = useRef<HTMLHeadingElement | HTMLParagraphElement>(null);
  const copyId = useId();
  useLayoutEffect(() => {
    const element = copy.current;
    if (element === null || expanded) return;
    const measure = () => setOverflows(element.scrollHeight > element.clientHeight + 1);
    measure();
    if (typeof ResizeObserver === "undefined") return;
    const observer = new ResizeObserver(measure);
    observer.observe(element);
    return () => observer.disconnect();
  }, [text, heading, expanded]);
  const label = t(FIELD_LABEL[field]);
  const expandLabel = t(expanded ? EXPAND_LABEL[field].close : EXPAND_LABEL[field].open);
  const disclosure = overflows ? <Button variant="link" size="sm" aria-controls={copyId} aria-expanded={expanded} aria-label={`${expandLabel} · ${label}`} onClick={() => setExpanded(value => !value)}>{expandLabel}</Button> : null;
  return <Row align="center" gap="normal" className="personal-inline-metadata">
    {heading ? <div className="personal-work-title-copy"><h1 ref={copy} id={copyId} className="personal-work-title-text" data-expanded={expanded || undefined}>{text}</h1>{disclosure}</div> : field !== "title" ? <div className="personal-work-goal-copy"><p ref={copy} id={copyId} className="personal-work-goal-text" data-expanded={expanded || undefined}>{text}</p>{disclosure}</div> : <p>{text}</p>}
  </Row>;
}

/** Rename or edit the instructions. Mounted while open, so each opening starts from the value now in force. */
export function WorkMetadataDialog({ api, target, document, field, onClose, returnFocusRef }: {
  api: ApiClient;
  target: ContextTarget;
  document: DashboardContextDetailViewOutput;
  field: "title" | "instructions";
  onClose: () => void;
  returnFocusRef?: RefObject<HTMLElement | null>;
}) {
  const [baseline, setBaseline] = useState(() => ({ value: document[field], revision: document.revision }));
  const [value, setValue] = useState(baseline.value);
  const form = useRef<HTMLFormElement>(null);
  const pending = useRef<{ fingerprint: string; intent: MutationIntent<DashboardContextMetadataPatchRequest> } | null>(null);
  const client = useQueryClient();
  const stale = document.revision !== baseline.revision;
  const label = t(FIELD_LABEL[field]);
  const mutation = useMutation({ mutationFn: async (request: DashboardContextMetadataPatchRequest) => {
    if (target.inferenceId !== null || document.context_id !== target.contextId || !takesMessages(document)) throw new Error("Metadata edits require a live Context that takes them");
    const fingerprint = JSON.stringify([target.connectionId, target.contextId, request]);
    const intent = pending.current?.fingerprint === fingerprint ? pending.current.intent : createMutationIntent(request);
    pending.current = { fingerprint, intent };
    await dashboardContextMetadataPatch(target.contextId, request, mutationRequestOptions(intent), api.fetch);
    pending.current = null;
    const key = queryKeys.contextsForConnection(target.connectionId);
    await client.cancelQueries({ queryKey: key });
    await client.invalidateQueries({ queryKey: key });
    onClose();
  }, onError: async (error) => {
    if (error instanceof ApiError && error.status === 409) {
      const key = queryKeys.contextsForConnection(target.connectionId);
      await client.cancelQueries({ queryKey: key });
      await client.invalidateQueries({ queryKey: key });
    }
  } });
  const reload = () => {
    setBaseline({ value: document[field], revision: document.revision });
    setValue(document[field]); pending.current = null; mutation.reset();
  };
  useEffect(() => {
    form.current?.querySelector<HTMLElement>("input, textarea")?.focus();
  }, []);
  const invalid = value.trim() === "";
  const blocked = mutation.isPending || stale || value === baseline.value || invalid;
  const close = () => { if (!mutation.isPending) onClose(); };
  return <AppDialog
    open
    title={t(field === "title" ? "personal.renameWork" : "personal.editInstructions")}
    heightTier="form"
    returnFocusRef={returnFocusRef}
    showHeaderClose={false}
    onClose={close}
    actions={<>
      {stale ? <Button variant="secondary" disabled={mutation.isPending} onClick={reload}>{t("personal.reloadWork")}</Button> : null}
      <Button variant="ghost" disabled={mutation.isPending} onClick={close}>{t("personal.cancelEdit")}</Button>
      <Button variant="primary" disabled={blocked} onClick={() => form.current?.requestSubmit()}>{t("personal.saveWork")}</Button>
    </>}
  >
    <Grid as="form" columns="implicit" gap="normal" ref={form} className="personal-metadata-form" onSubmit={(event) => {
      event.preventDefault();
      if (!blocked) mutation.mutate({ expected_revision: baseline.revision, [field]: value });
    }}>
      <TextField multiline={field === "instructions"} rows={field === "instructions" ? 5 : undefined} label={label} value={value} onChange={setValue} disabled={mutation.isPending} />
      {stale ? <p role="status">{t("personal.metadataChanged")}</p> : null}
      <FailureNote failure={mutation.error} />
    </Grid>
  </AppDialog>;
}
