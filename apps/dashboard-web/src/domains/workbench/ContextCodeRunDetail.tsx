import { ApiError } from "@/infra/platform/apiError";
import { t } from "@/infra/i18n/t";
import { useState } from "react";
import type { ContextFocus, ContextPage, ContextTarget } from "@/app/contextTarget";
import { useConnectionApi } from "@/app/useConnectionApi";
import { useContextProgressQuery } from "@/domains/personal/contextQueries";
import { SourceUnavailable } from "@/domains/personal/ContextQueryView";
import { CodeRunDetailBody, type CodeRunDetailPaneKey } from "./CodeRunDetailBody";
import { useCodeRun, useCodeRunFiles, useCodeRunPrompt } from "./codeRunQueries";

type Navigate = (target: ContextTarget, page?: ContextPage, focus?: ContextFocus | null) => void;

/** One CodeRun's recorded detail, and where its rows lead. What it read and which files it touched are read once their pane asks. */
export function ContextCodeRunDetail({ target, codeRunId, inferenceName = null, onNavigate, pane, onPaneChange }: {
  target: ContextTarget;
  codeRunId: string;
  inferenceName?: string | null;
  onNavigate: Navigate;
  pane: CodeRunDetailPaneKey;
  onPaneChange: (pane: CodeRunDetailPaneKey) => void;
}) {
  const { api } = useConnectionApi(target.connectionId);
  const [promptRequested, setPromptRequested] = useState(false);
  const detail = useCodeRun(api, target, codeRunId);
  const files = useCodeRunFiles(api, target, codeRunId, pane === "changes");
  const prompt = useCodeRunPrompt(api, target, codeRunId, promptRequested);
  // A WorkItem is named by its goal, which the Context's current work carries.
  const work = useContextProgressQuery(api, pane === "changes" ? target : null);
  if (api === null) return <SourceUnavailable />;
  if (detail.error instanceof ApiError && detail.error.status === 404) return <p role="status">{t("workbench.codeRun.gone")}</p>;
  return <CodeRunDetailBody
    connectionId={target.connectionId}
    detailQuery={detail}
    filesQuery={files}
    inferenceName={inferenceName}
    onOpenInference={(inferenceId) => onNavigate({ ...target, inferenceId }, "records", { kind: "inference" })}
    onOpenFile={(location) => onNavigate(target, "files", { kind: "file", root: location.root, path: location.relative_path })}
    onOpenWorkItem={(workItemId) => onNavigate({ ...target, inferenceId: null }, "progress", { kind: "work_item", workItemId })}
    onPaneChange={onPaneChange}
    onRequestPrompt={() => setPromptRequested(true)}
    pane={pane}
    promptQuery={prompt}
    promptRequested={promptRequested}
    workItemGoal={(workItemId) => work.data?.work_items.find((item) => item.work_item_id === workItemId)?.goal ?? null}
  />;
}
