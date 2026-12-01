import type { ContextTarget, ContextFocus, ContextPage } from "@/app/contextTarget";
import type { DashboardStepRefOutput } from "@/generated/ui/schemas";
import { useConnectionApi } from "@/app/useConnectionApi";
import { ContextQueryView } from "@/domains/personal/ContextQueryView";
import { useContextStepFullContext } from "./contextStepQueries";
import { StepObservationSection } from "./StepObservationSection";

type Navigate = (target: ContextTarget, page: ContextPage, focus?: ContextFocus | null) => void;
export function ContextRunNamespace({ connectionId, step, onNavigate }: { connectionId: string; step: DashboardStepRefOutput; onNavigate: Navigate }) {
  const target = { connectionId, contextId: step.context_id, runId: step.run_id };
  const { api } = useConnectionApi(connectionId);
  const query = useContextStepFullContext(api, target, step.step_id);
  return <ContextQueryView connectionId={connectionId} query={query}>{(snapshot) => <StepObservationSection context={snapshot} onOpenHandle={(publicPath) => onNavigate(target, "records", { kind: "handle", stepId: step.step_id, publicPath })} onOpenVariable={(publicPath) => onNavigate(target, "records", { kind: "variable", stepId: step.step_id, publicPath })} />}</ContextQueryView>;
}
