import { Article, Database } from "@phosphor-icons/react";
import { useWorkspaceNavigation } from "@/app/useWorkspaceNavigation";
import { useObservabilityConnectionId } from "./observabilityQueries";
import { ContextStepDetail } from "@/domains/workbench/ContextStepDetail";
import { t } from "@/infra/i18n/t";
import { SurfaceEmptyState } from "@/primitives/SurfaceEmptyState";
import { Panel } from "./SystemViewPrimitives";
import { stepNumber } from "@/infra/stepNumber";

export function StepTranscriptReader({ contextId, runId, stepId, stepIdx }: { contextId: string; runId: string; stepId: string | null; stepIdx: number | null }) {
  const connectionId = useObservabilityConnectionId();
  const { openContext } = useWorkspaceNavigation();
  return <Panel icon={<Article size={16} />} note={t("observability.transcript.exactNote")} title={stepIdx === null ? t("observability.transcript.title") : t("observability.transcript.titleForStep", { step: stepNumber(stepIdx) })}>
    {stepId === null ? <SurfaceEmptyState icon={<Database aria-hidden="true" size={20} />} title={t("observability.transcript.noSelectionTitle")} body={t("observability.transcript.noSelectionDetail")} /> : <ContextStepDetail target={{ connectionId, contextId, runId }} stepId={stepId} onNavigate={openContext} />}
  </Panel>;
}
