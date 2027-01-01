import { t } from "@/infra/i18n/t";
import { FailureDetails, ModelFailureDetails } from "@/infra/platform/failurePresentation";
import type { ProviderTestResponse } from "@/generated/ui/schemas";
import { providerTestFailureAction, providerTestFailureLine } from "./modelConnect";

/**
 * What a model test found. A failure leads with what it means and what to do;
 * the provider's own text stays available as evidence, because it is written for
 * whoever debugs the provider and repeats itself several times over.
 */
export function ProviderTestOutcome({ response }: { response: ProviderTestResponse }) {
  if (response.ok) {
    return <p className="settings-model-detail-notice status-ok"><strong>{t("modelRegistry.providerTest.passed")}</strong>{response.output ? <span>{response.output}</span> : null}{response.request_url ? <small>{t("failure.modelFailureDetail.line", { label: t("failure.modelFailureDetail.url"), value: response.request_url })}</small> : null}</p>;
  }
  const action = providerTestFailureAction(response);
  // A refusal called no provider, so there is nothing technical to show.
  const details = response.refusal != null ? null : response.model_failure == null ? <FailureDetails evidence={response.message} /> : <ModelFailureDetails failure={response.model_failure} />;
  return <div className="settings-model-detail-notice status-error" role="alert">
    <strong>{providerTestFailureLine(response)}</strong>
    {action === null ? null : <span>{action}</span>}
    {details}
  </div>;
}
