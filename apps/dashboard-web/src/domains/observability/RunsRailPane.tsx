import { Stack, Text } from "@/primitives/StyleUtilities";
import { interactionTitle } from "@/infra/i18n/systemLabels";
import { Database } from "@phosphor-icons/react";
import type { UseQueryResult } from "@tanstack/react-query";
import { t } from "@/infra/i18n/t";
import type { DashboardInferenceSummaryViewOutput } from "@/generated/ui/schemas";
import { LeafCard } from "@/primitives/LeafCard";
import { SurfaceEmptyState } from "@/primitives/SurfaceEmptyState";
import { PanelBody, fmtNum } from "./SystemViewPrimitives";
import type { DashboardAttentionListResponseOutput } from "@/generated/ui/schemas";
import { needsHandling } from "./AttentionPanel";

function attentionCountsByRun(
  attention: DashboardAttentionListResponseOutput,
): ReadonlyMap<string, number> {
  const counts = new Map<string, number>();
  for (const group of attention) {
    if (!needsHandling(group) || group.inference_id === null || group.inference_id === undefined) {
      continue;
    }
    counts.set(group.inference_id, (counts.get(group.inference_id) ?? 0) + 1);
  }
  return counts;
}

function rankRunSummaries(
  runs: readonly DashboardInferenceSummaryViewOutput[],
  attention: DashboardAttentionListResponseOutput,
): readonly DashboardInferenceSummaryViewOutput[] {
  const counts = attentionCountsByRun(attention);
  return [...runs].sort(
    (left, right) =>
      (counts.get(right.inference_id) ?? 0) - (counts.get(left.inference_id) ?? 0),
  );
}

export function RunsRailPane({
  query,
  attention,
  contextLabel,
  selectedRunId,
  onSelectRun,
}: {
  query: UseQueryResult<readonly DashboardInferenceSummaryViewOutput[]>;
  attention: DashboardAttentionListResponseOutput;
  contextLabel: string;
  selectedRunId: string | null;
  onSelectRun: (inferenceId: string) => void;
}) {
  const counts = attentionCountsByRun(attention);
  return (
    <Stack gap="normal" className="observability-rail-scroll">
      <Text as="div" role="metadata" className="observability-rail-heading">
        {t("observability.systemView.rail.runsLabel", { context: contextLabel })}
      </Text>
      <PanelBody query={query}>
        {(runs) =>
          runs.length ? (
            <Stack gap="0">
              {rankRunSummaries(runs, attention).map((run) => {
                const open = counts.get(run.inference_id) ?? 0;
                return (
                  <LeafCard
                    as="button"
                    aria-selected={selectedRunId === run.inference_id}
                    className="observability-rail-row"
                    contentClassName="observability-rail-row-content"
                    key={run.inference_id}
                    onClick={() => onSelectRun(run.inference_id)}
                    selected={selectedRunId === run.inference_id}
                    tone={open > 0 ? "danger" : "neutral"}
                  >
                    <span className="observability-rail-row-name">{interactionTitle(run.name)}</span>
                    {open > 0 ? (
                      <span className="chip is-blocked observability-rail-flag">{fmtNum(open)}</span>
                    ) : (
                      <code>{t(`personal.runPhase.${run.phase}`)}</code>
                    )}
                  </LeafCard>
                );
              })}
            </Stack>
          ) : (
            <SurfaceEmptyState
              body={t("observability.systemView.rail.runSelectLabel")}
              icon={<Database aria-hidden="true" size={20} />}
              title={t("observability.systemView.rail.noRunsOption")}
            />
          )
        }
      </PanelBody>
      <Text as="p" role="supporting" className="observability-rail-note">
        {t("observability.systemView.rail.runsOrderNote")}
      </Text>
    </Stack>
  );
}
