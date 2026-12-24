import { useState } from "react";
import type { ContextTarget } from "@/app/contextTarget";
import { useConnectionApi } from "@/app/useConnectionApi";
import type { DashboardInferenceRequestRefOutput } from "@/generated/ui/schemas";
import { t } from "@/infra/i18n/t";
import { Button } from "@/primitives/Button";
import { Grid, Row, Text } from "@/primitives/StyleUtilities";
import { formatAbsoluteInstant } from "@/primitives/timeFormat";
import { ProductSection } from "@/shell/ProductPage";
import { ReadState } from "./CodeRunDetailBody";
import { PromptMessages } from "./CodeRunDetailRecords";
import { useInferenceRequest, useInferenceRequests } from "./codeRunQueries";

function requestLabel(request: DashboardInferenceRequestRefOutput): string {
  return request.purpose === "naming" ? t("workbench.inferenceRequest.naming") : t("workbench.inferenceRequest.turn", { number: request.turn + 1 });
}

function InferenceRequest({ target, request }: { target: ContextTarget; request: DashboardInferenceRequestRefOutput }) {
  const { api } = useConnectionApi(target.connectionId);
  const [open, setOpen] = useState(false);
  const content = useInferenceRequest(api, target, request.request_id, open);
  return <section>
    <Row align="baseline" gap="normal">
      <Button aria-expanded={open} onClick={() => setOpen((value) => !value)} size="sm" variant="link">{requestLabel(request)}</Button>
      <Text role="metadata">{formatAbsoluteInstant(request.requested_at)} · {request.model_id}</Text>
    </Row>
    {open ? <><ReadState connectionId={target.connectionId} read={content} />{content.data === undefined ? null : <PromptMessages messages={content.data.messages} />}</> : null}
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
      {items === undefined ? null : items.length === 0 ? <Text as="p" role="supporting">{t("workbench.inferenceRequest.none")}</Text> : items.map((request) => <InferenceRequest key={request.request_id} request={request} target={target} />)}
      {requests.hasNextPage ? <Button disabled={requests.isFetchingNextPage} onClick={() => { void requests.fetchNextPage(); }} size="sm" variant="secondary">{t("workbench.inferenceRequest.earlier")}</Button> : null}
    </Grid> : <Button onClick={() => setRequested(true)} size="sm" variant="secondary">{t("workbench.codeRun.loadPrompt")}</Button>}
  </ProductSection>;
}
