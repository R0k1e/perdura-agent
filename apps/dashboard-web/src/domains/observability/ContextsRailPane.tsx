import { Stack, Text } from "@/primitives/StyleUtilities";
import { Database } from "@phosphor-icons/react";
import type { UseQueryResult } from "@tanstack/react-query";
import { t } from "@/infra/i18n/t";
import type { DashboardContextDirectoryItemViewOutput } from "@/generated/ui/schemas";
import { LeafCard } from "@/primitives/LeafCard";
import { SurfaceEmptyState } from "@/primitives/SurfaceEmptyState";
import { PanelBody, displayContext, fmtNum } from "./SystemViewPrimitives";
import type { DashboardAttentionListResponseOutput } from "@/generated/ui/schemas";
import { needsHandling } from "./AttentionPanel";

/**
 * Open attention decides the order. A rail that lists Contexts in their recorded
 * order asks the reader to scan for the one that is failing, which is the work
 * this surface exists to do for them.
 */
export function rankContexts(
  contexts: readonly DashboardContextDirectoryItemViewOutput[],
  attention: DashboardAttentionListResponseOutput,
): readonly DashboardContextDirectoryItemViewOutput[] {
  const counts = attentionCountsByContext(attention);
  return [...contexts].sort(
    (left, right) =>
      (counts.get(right.context_id) ?? 0) - (counts.get(left.context_id) ?? 0),
  );
}

function attentionCountsByContext(
  attention: DashboardAttentionListResponseOutput,
): ReadonlyMap<string, number> {
  const counts = new Map<string, number>();
  for (const group of attention) {
    if (!needsHandling(group) || group.context_id === null || group.context_id === undefined) {
      continue;
    }
    counts.set(group.context_id, (counts.get(group.context_id) ?? 0) + 1);
  }
  return counts;
}

/** The recorded lifecycle, or whether the Context can be read when none is recorded. */
function contextState(context: DashboardContextDirectoryItemViewOutput): string {
  return context.lifecycle == null
    ? t(`observability.systemView.rail.availability.${context.availability}`)
    : t(`personal.lifecycle.${context.lifecycle}`);
}

export function ContextsRailPane({
  query,
  attention,
  selectedContextId,
  onSelectContext,
}: {
  query: UseQueryResult<readonly DashboardContextDirectoryItemViewOutput[]>;
  attention: DashboardAttentionListResponseOutput;
  selectedContextId: string | null;
  onSelectContext: (contextId: string) => void;
}) {
  const counts = attentionCountsByContext(attention);
  return (
    <Stack gap="normal" className="observability-rail-scroll">
      <Text as="div" role="metadata" className="observability-rail-heading">
        {t("observability.systemView.rail.contextsLabel")}
      </Text>
      <PanelBody query={query}>
        {(contexts) =>
          contexts.length ? (
            <Stack gap="0">
              {rankContexts(contexts, attention).map((context) => {
                const open = counts.get(context.context_id) ?? 0;
                return (
                  <LeafCard
                    as="button"
                    aria-selected={selectedContextId === context.context_id}
                    className="observability-rail-row"
                    contentClassName="observability-rail-row-content"
                    key={context.context_id}
                    onClick={() => onSelectContext(context.context_id)}
                    selected={selectedContextId === context.context_id}
                    tone={open > 0 ? "danger" : "neutral"}
                  >
                    <span className="observability-rail-row-name">{displayContext(context)}</span>
                    {open > 0 ? (
                      <span className="chip is-blocked observability-rail-flag">{fmtNum(open)}</span>
                    ) : (
                      <span className="observability-rail-state">{contextState(context)}</span>
                    )}
                  </LeafCard>
                );
              })}
            </Stack>
          ) : (
            <SurfaceEmptyState
              body={t("observability.systemView.rail.contextSelectLabel")}
              icon={<Database aria-hidden="true" size={20} />}
              title={t("observability.systemView.rail.noContextsOption")}
            />
          )
        }
      </PanelBody>
      <Text as="p" role="supporting" className="observability-rail-note">
        {t("observability.systemView.rail.contextsOrderNote")}
      </Text>
    </Stack>
  );
}
