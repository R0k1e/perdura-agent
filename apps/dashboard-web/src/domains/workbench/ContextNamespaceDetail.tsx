import type { ContextFocus, ContextPage, ContextTarget } from "@/app/contextTarget";
import { useConnectionApi } from "@/app/useConnectionApi";
import { ContextQueryView } from "@/domains/personal/ContextQueryView";
import { t } from "@/infra/i18n/t";
import { HandleDetailInspector } from "./HandleRail";
import { VariableDetailInspector } from "./DataPlaneEntry";
import { toHandleViewModels } from "./recordedStepModels";
import { useContextStepFullContext } from "./contextStepQueries";

export function ContextNamespaceDetail({ target, focus, onNavigate }: { target: ContextTarget; focus: Extract<ContextFocus, { kind: "handle" | "variable" }>; onNavigate: (target: ContextTarget, page?: ContextPage, focus?: ContextFocus | null) => void }) {
  const { api } = useConnectionApi(target.connectionId);
  const context = useContextStepFullContext(api, target, focus.stepId);
  return <ContextQueryView connectionId={target.connectionId} query={context}>{(snapshot) => {
    if (focus.kind === "handle") {
      const handle = toHandleViewModels(snapshot).find((item) => item.publicPath === focus.publicPath);
      return handle === undefined ? <p role="status">{t("workbench.taskCanvas.handleUnavailable")}</p> : <HandleDetailInspector handle={handle} />;
    }
    const variable = snapshot.live_variables?.find((item) => item.public_path === focus.publicPath);
    if (variable === undefined) return <p role="status">{t("workbench.taskCanvas.variableUnavailable")}</p>;
    return <VariableDetailInspector variable={variable} memory={snapshot.variable_memory ?? null} observedStepIndex={snapshot.step_seq} attribution={snapshot.variable_attribution?.find((item) => item.public_path === focus.publicPath) ?? null} onOpenStep={(stepId) => onNavigate(target, "records", { kind: "step", stepId })} />;
  }}</ContextQueryView>;
}
