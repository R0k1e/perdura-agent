import { useState } from "react";
import type { ContextFocus, ContextPage, ContextTarget } from "@/app/contextTarget";
import { useConnectionApi } from "@/app/useConnectionApi";
import { ContextQueryView, SourceUnavailable } from "@/domains/personal/ContextQueryView";
import { useContextStep, useContextStepDetail, useContextStepFileEvidence, useContextStepFullContext } from "./contextStepQueries";
import { StepDetailBody, type StepDetailPaneKey } from "./StepDetailBody";
import { StepRecordedFileTouches } from "./StepRecordedFileTouches";

type Navigate = (target: ContextTarget, page?: ContextPage, focus?: ContextFocus | null) => void;

/** One recorded Step's reads, and where its rows lead. Nothing here reads another Step. */
export function useStepDetailReads(target: ContextTarget, stepId: string, onNavigate: Navigate) {
  const { api } = useConnectionApi(target.connectionId);
  const step = useContextStep(api, target, stepId);
  const detail = useContextStepDetail(api, target, stepId);
  const context = useContextStepFullContext(api, target, stepId);
  const files = useContextStepFileEvidence(api, target, stepId);
  return {
    api,
    step,
    detail,
    context,
    recordedFileTouches: <ContextQueryView connectionId={target.connectionId} query={files}>{(evidence) => <StepRecordedFileTouches activity={evidence} onOpenFile={(location) => onNavigate(target, "files", { kind: "file", root: location.root, path: location.relative_path })} />}</ContextQueryView>,
    onOpenHandle: (publicPath: string) => onNavigate(target, "records", { kind: "handle", stepId, publicPath }),
    onOpenVariable: (publicPath: string) => onNavigate(target, "records", { kind: "variable", stepId, publicPath }),
    onOpenWorkItem: (workItemId: string) => onNavigate({ ...target, runId: null }, "progress", { kind: "work_item", workItemId }),
  };
}

/** A recorded Step inside a host's own panel, with no Step navigation of its own. */
export function ContextStepDetail({ target, stepId, onNavigate }: { target: ContextTarget; stepId: string; onNavigate: Navigate }) {
  const { api, step, detail, context, recordedFileTouches, onOpenHandle, onOpenVariable, onOpenWorkItem } = useStepDetailReads(target, stepId, onNavigate);
  const [pane, setPane] = useState<StepDetailPaneKey>("output");
  if (api === null) return <SourceUnavailable />;
  return (
    <div className="step-detail-embedded">
      <StepDetailBody connectionId={target.connectionId} detailQuery={detail} exactContextQuery={context} key={stepId} onOpenHandle={onOpenHandle} onOpenVariable={onOpenVariable} onOpenWorkItem={onOpenWorkItem} onPaneChange={setPane} pane={pane} recordedFileTouches={recordedFileTouches} step={step.data ?? null} />
    </div>
  );
}
