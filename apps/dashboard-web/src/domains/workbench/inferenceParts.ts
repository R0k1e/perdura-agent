import type { DashboardInferenceSummaryViewOutput } from "@/generated/ui/schemas";
import { interactionTitle } from "@/infra/i18n/systemLabels";
import { t } from "@/infra/i18n/t";

type Inference = DashboardInferenceSummaryViewOutput;

export type InferencePart = {
  members: readonly Inference[];
  label: string;
};

/** Use the complete newest-first list, even when measurements span several pages. */
export function inferenceParts(runs: readonly Inference[]): ReadonlyMap<string, InferencePart> {
  const groups = new Map<string, Inference[]>();
  for (const run of runs) {
    if (run.maintenance) continue;
    const id = run.first_inference_id ?? run.inference_id;
    const members = groups.get(id);
    if (members === undefined) groups.set(id, [run]);
    else members.push(run);
  }
  const parts = new Map<string, InferencePart>();
  for (const [id, members] of groups) {
    const count = members.length;
    if (count < 2 || members.at(-1)?.inference_id !== id) continue;
    members.forEach((run, index) => {
      const label = t("workbench.inferenceRequest.part", { number: count - index, count });
      parts.set(run.inference_id, { members, label });
    });
  }
  return parts;
}

export function inferenceLabels(runs: readonly Inference[]): ReadonlyMap<string, string> {
  const parts = inferenceParts(runs);
  return new Map(runs.map(run => {
    const part = parts.get(run.inference_id);
    const title = run.maintenance ? t("personal.activityLine.trigger.maintenance") : interactionTitle(run.name) || run.inference_id;
    return [run.inference_id, part === undefined ? title : t("workbench.inferenceRequest.partTitle", { part: part.label, title })];
  }));
}
