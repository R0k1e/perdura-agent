import { Grid, Row } from "@/primitives/StyleUtilities";
import { diagnosticTitle } from "@/infra/i18n/systemLabels";
import { WarningOctagon } from "@phosphor-icons/react";
import type { DashboardHealthReportViewOutput } from "@/generated/ui/schemas";
import { t } from "@/infra/i18n/t";
import { Button } from "@/primitives/Button";
import { LeafCard } from "@/primitives/LeafCard";
import { groupTitle, needsHandling, selectionFor, type AttentionSelection } from "./AttentionPanel";
import type { DashboardAttentionListResponseOutput, RuntimeStatsViewOutput } from "@/generated/ui/schemas";

export type VerdictTarget = {
  readonly id: string;
  readonly label: string;
  readonly severity: "warning" | "error";
  readonly selection: AttentionSelection | null;
};

export type Verdict = {
  readonly needsAttention: boolean;
  readonly failingCheckCount: number;
  readonly errorGroupCount: number;
  readonly warningGroupCount: number;
  readonly degradationCode: string | null;
  readonly targets: readonly VerdictTarget[];
};

/**
 * Whether anything needs handling now, composed from the three reads that can
 * answer it. It is recomputed on every read and never stored: there is no
 * acknowledged state, so a group that stopped occurring stops counting on its
 * own.
 *
 * A warning does not turn the verdict. A surface that is always amber has
 * stopped saying anything, so only a failing health check, a degraded process
 * boundary, or an error-severity group does.
 */
export function buildVerdict(input: {
  health: DashboardHealthReportViewOutput | undefined;
  stats: RuntimeStatsViewOutput | undefined;
  attention: DashboardAttentionListResponseOutput | undefined;
}): Verdict {
  const failingChecks = (input.health?.items ?? []).filter(
    (item) => item.status !== "ok",
  );
  const failedChecks = failingChecks.filter((item) => item.status === "failed");
  // A superseded group is history: listed, never counted.
  const groups = (input.attention ?? []).filter(needsHandling);
  const errorGroups = groups.filter((group) => group.severity === "error");
  const degradationCode = input.stats?.process_boundary.degradation_code ?? null;
  const targets: VerdictTarget[] = [
    ...failingChecks.map((item) => ({
      id: `health:${item.id}`,
      label: diagnosticTitle(item.title),
      // "failed" is the health vocabulary's error; "warning" and "unknown"
      // are stated but do not by themselves turn the verdict.
      severity: item.status === "failed" ? ("error" as const) : ("warning" as const),
      selection: null,
    })),
    ...errorGroups.map((group) => ({
      id: `attention:${group.context_id ?? ""}:${group.inference_id ?? ""}:${group.kind}:${group.subject}`,
      label: groupTitle(group),
      severity: "error" as const,
      selection: selectionFor(group),
    })),
  ];
  return {
    needsAttention:
      failedChecks.length > 0 || errorGroups.length > 0 || degradationCode !== null,
    failingCheckCount: failingChecks.length,
    errorGroupCount: errorGroups.length,
    warningGroupCount: groups.length - errorGroups.length,
    degradationCode,
    targets,
  };
}

/** The headline names only the counts that are not zero. */
function verdictLine(verdict: Verdict): string {
  const checks = verdict.failingCheckCount;
  const groups = verdict.errorGroupCount;
  if (checks > 0 && groups > 0) return t("observability.verdict.attentionChecksAndGroups", { checks, groups });
  if (checks > 0) return t("observability.verdict.attentionChecks", { checks });
  if (groups > 0) return t("observability.verdict.attentionGroups", { groups });
  return t("observability.verdict.attentionBoundary");
}

function verdictDetail(verdict: Verdict): string {
  const warnings = verdict.warningGroupCount;
  if (verdict.degradationCode !== null) {
    const code = verdict.degradationCode;
    return warnings > 0
      ? t("observability.verdict.boundaryDegradedWarnings", { code, warnings })
      : t("observability.verdict.boundaryDegraded", { code });
  }
  return warnings > 0
    ? t("observability.verdict.boundaryIntactWarnings", { warnings })
    : t("observability.verdict.boundaryIntact");
}

function VerdictTargetChip({
  target,
  onSelect,
}: {
  target: VerdictTarget;
  onSelect: (selection: AttentionSelection) => void;
}) {
  const className = `chip observability-target is-${target.severity}`;
  const selection = target.selection;
  if (selection === null) {
    return <span className={className}>{target.label}</span>;
  }
  return (
    <Button className={className} onClick={() => onSelect(selection)} variant="chip">
      {target.label}
    </Button>
  );
}

export function ObservabilityVerdict({
  verdict,
  sampledAt,
  onSelect,
}: {
  verdict: Verdict;
  sampledAt: string;
  onSelect: (selection: AttentionSelection) => void;
}) {
  if (!verdict.needsAttention) {
    return null;
  }
  return (
    <LeafCard
      as="article"
      aria-live="polite"
      className="observability-verdict"
      contentClassName="observability-verdict-content"
      tone="danger"
    >
      <Grid as="span" columns="single" gap="0" className="observability-verdict-mark" aria-hidden="true">
        <WarningOctagon size={18} weight="fill" />
      </Grid>
      <Grid columns="single" gap="tight" className="observability-verdict-body">
        <strong>{verdictLine(verdict)}</strong>
        <span>{verdictDetail(verdict)}</span>
        {verdict.targets.length === 0 ? null : (
          <Row gap="tight" className="observability-verdict-targets">
            {verdict.targets.map((target) => (
              <VerdictTargetChip key={target.id} onSelect={onSelect} target={target} />
            ))}
          </Row>
        )}
      </Grid>
      <Grid columns="single" gap="tight" className="perdura-text-metadata observability-verdict-aside">
        <span className="observability-sampled">
          {t("observability.runtime.sampledAt", { time: sampledAt })}
        </span>
      </Grid>
    </LeafCard>
  );
}
