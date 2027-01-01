import { useState } from "react";
import type { ContextTarget } from "@/app/contextTarget";
import { useConnectionApi } from "@/app/useConnectionApi";
import type { DashboardInferenceRequestRefOutput, DashboardInferenceRequestViewOutput } from "@/generated/ui/schemas";
import { t } from "@/infra/i18n/t";
import { DisclosurePanel } from "@/primitives/DisclosurePanel";
import { RecordedOutput } from "@/primitives/RecordedOutput";
import { ResourceAttachment } from "@/domains/files/ResourceAttachment";
import { providerMessageBlockField } from "@/primitives/ProviderMessageContent";
import { Button } from "@/primitives/Button";
import { Grid, Row, Text } from "@/primitives/StyleUtilities";
import { formatAbsoluteInstant } from "@/primitives/timeFormat";
import { ProductSection } from "@/shell/ProductPage";
import { ReadState } from "./CodeRunDetailBody";
import { PromptMessages } from "./CodeRunDetailRecords";
import { useInferenceRequest, useInferenceRequests } from "./codeRunQueries";
import { requestSectionLabel } from "./format";

function requestLabels(items: DashboardInferenceRequestRefOutput[]) {
  // The list is newest first. Count sendings in the order they happened.
  const sent = new Map<string, number>();
  return [...items].reverse().map(request => {
    const key = `${request.purpose}:${request.turn}`;
    const number = (sent.get(key) ?? 0) + 1;
    sent.set(key, number);
    const label = request.purpose === "naming"
      ? t("workbench.inferenceRequest.naming")
      : t(request.purpose === "maintenance" ? "workbench.inferenceRequest.maintenance" : "workbench.inferenceRequest.turn", { number: request.turn + 1 });
    return { request, label: number === 1 ? label : t("workbench.inferenceRequest.repeated", { label, number }) };
  }).reverse();
}

function TurnEvidence({ target, request }: { target: ContextTarget; request: DashboardInferenceRequestViewOutput }) {
  const parts = request.sections;
  return <Grid columns="single" gap="normal">
    {parts == null ? <Text role="metadata">{t("workbench.inferenceRequest.unavailable")}</Text> : <>
      <Grid columns="implicit" gap="tight" as="dl" className="code-run-meta-grid">
        {Object.entries(parts).map(([section, count]) => <div key={section}>
          <dt>{requestSectionLabel(section)}</dt><dd>{t("workbench.codeRun.characters", { count })}</dd>
        </div>)}
      </Grid>
      {request.inputs.map(item => <RecordedOutput key={item.message_id} text={item.text} />)}
      {request.guides.length === 0 ? null : <DisclosurePanel summary={t("workbench.inferenceRequest.guides", { count: request.guides.length })}>
        {request.guides.map((text, index) => <RecordedOutput key={index} text={text} />)}
      </DisclosurePanel>}
      {request.memory_hits.length === 0 ? null : <DisclosurePanel summary={t("workbench.inferenceRequest.memory", { count: request.memory_hits.length })}>
        {request.memory_hits.map((text, index) => <RecordedOutput key={index} text={text} />)}
      </DisclosurePanel>}
      {request.media.map((block, index) => <Row key={index} align="baseline" gap="normal">
        <ResourceAttachment connectionId={target.connectionId} contextId={target.contextId}
          resourceId={providerMessageBlockField(block, "resource_id")} name={providerMessageBlockField(block, "filename")} />
        <Text role="metadata">{providerMessageBlockField(block, "media_type")}</Text>
      </Row>)}
      {request.purpose !== "maintenance" ? null : <Grid columns="single" gap="tight">
        <Text role="metadata">{t("workbench.inferenceRequest.retained", { steps: request.kept_steps.length, leaving: request.leaving.length, unshown: request.unshown.length })}</Text>
        {request.kept_steps.length === 0 ? null : <code>{request.kept_steps.join(", ")}</code>}
      </Grid>}
    </>}
    <DisclosurePanel defaultOpen={parts == null} summary={t("workbench.inferenceRequest.messages")}>
      <PromptMessages messages={request.messages} />
    </DisclosurePanel>
  </Grid>;
}

function InferenceRequest({ target, request, label }: { target: ContextTarget; request: DashboardInferenceRequestRefOutput; label: string }) {
  const { api } = useConnectionApi(target.connectionId);
  const [open, setOpen] = useState(false);
  const content = useInferenceRequest(api, target, request.request_id, open);
  return <section>
    <Row align="baseline" gap="normal">
      <Button aria-expanded={open} onClick={() => setOpen((value) => !value)} size="sm" variant="link">{label}</Button>
      <Text role="metadata">{formatAbsoluteInstant(request.requested_at)} · {request.model_id}</Text>
    </Row>
    {open ? <><ReadState connectionId={target.connectionId} read={content} />{content.data === undefined ? null : <TurnEvidence target={target} request={content.data} />}</> : null}
  </section>;
}

/** What the model read in each request of one Inference, answered or not. The raw records hold it, so it is read only when asked for. */
export function InferenceRequests({ target }: { target: ContextTarget }) {
  const { api } = useConnectionApi(target.connectionId);
  const [requested, setRequested] = useState(false);
  const requests = useInferenceRequests(api, target, requested);
  const items = requests.data?.pages.flatMap((page) => page.items);
  return <ProductSection title={t("workbench.codeRun.promptHeading")}>
    {requested ? <Grid columns="single" gap="tight">
      <ReadState connectionId={target.connectionId} read={requests} />
      {items === undefined ? null : items.length === 0 ? <Text as="p" role="supporting">{t("workbench.inferenceRequest.none")}</Text> : requestLabels(items).map(({ request, label }) => <InferenceRequest key={request.request_id} request={request} label={label} target={target} />)}
      {requests.hasNextPage ? <Button disabled={requests.isFetchingNextPage} onClick={() => { void requests.fetchNextPage(); }} size="sm" variant="secondary">{t("workbench.inferenceRequest.earlier")}</Button> : null}
    </Grid> : <Button onClick={() => setRequested(true)} size="sm" variant="secondary">{t("workbench.codeRun.loadPrompt")}</Button>}
  </ProductSection>;
}
