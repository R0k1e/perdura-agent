import { Cluster, Grid, Inline, Row, Text } from "@/primitives/StyleUtilities";
import { WarningOctagon } from "@phosphor-icons/react";
import { providerDisplayName } from "@/domains/modelRegistry/subscriptionImport";
import { t } from "@/infra/i18n/t";
import { fmtNum } from "./SystemViewPrimitives";
import type { RunObservabilityViewOutput } from "@/generated/ui/schemas";
import { stepNumber } from "@/infra/stepNumber";

type ObservedStep = RunObservabilityViewOutput["steps"][number];
type TextSize = {
  readonly current: { readonly characters: number };
  readonly character_delta: number;
};

function signed(value: number): string {
  return value > 0 ? `+${fmtNum(value)}` : fmtNum(value);
}

function TextSizeValue({ size }: { size: TextSize }) {
  return (
    <Grid as="span" columns="single" gap="tight" className="observability-diagnostic-size">
      <strong>{t("observability.stepDiagnostics.characters", { count: fmtNum(size.current.characters) })}</strong>
      <small>
        {t("observability.stepDiagnostics.characterDelta", {
          delta: signed(size.character_delta),
        })}
      </small>
    </Grid>
  );
}

function DiagnosticRow({ label, size }: { label: string; size: TextSize }) {
  return (
    <Cluster wrap="nowrap" align="baseline" justify="space-between" className="perdura-text-metadata observability-diagnostic-row">
      <span>{label}</span>
      <TextSizeValue size={size} />
    </Cluster>
  );
}

function ContextSection({ step }: { step: ObservedStep }) {
  if (step.context === null) {
    return (
      <Grid columns="implicit" gap="normal" className="observability-diagnostic-card">
        <h4>{t("observability.stepDiagnostics.contextTitle")}</h4>
        <Text as="p" role="supporting" className="observability-empty-note">
          {t("observability.stepDiagnostics.notRecorded")}
        </Text>
      </Grid>
    );
  }
  return (
    <Grid columns="implicit" gap="normal" className="observability-diagnostic-card">
      <h4>{t("observability.stepDiagnostics.contextTitle")}</h4>
      <Grid columns="implicit" gap="tight" className="observability-diagnostic-rows">
        <DiagnosticRow
          label={t("observability.stepAxis.series.staticPrompt")}
          size={step.context.static_prompt}
        />
        <DiagnosticRow
          label={t("observability.stepAxis.series.dataPlane")}
          size={step.context.data_plane}
        />
        <DiagnosticRow
          label={t("observability.stepAxis.series.retainedHistory")}
          size={step.context.retained_history}
        />
        <DiagnosticRow
          label={t("observability.stepAxis.series.mailbox")}
          size={step.context.current_mailbox}
        />
        <DiagnosticRow
          label={t("observability.stepAxis.series.providerMessages")}
          size={step.context.provider_messages}
        />
      </Grid>
    </Grid>
  );
}

function NamespaceSection({ step }: { step: ObservedStep }) {
  if (step.namespace === null || !step.namespace.available) {
    return (
      <Grid columns="implicit" gap="normal" className="observability-diagnostic-card">
        <h4>{t("observability.stepDiagnostics.namespaceTitle")}</h4>
        <Text as="p" role="supporting" className="observability-empty-note">
          {t("observability.stepDiagnostics.notRecorded")}
        </Text>
      </Grid>
    );
  }
  const categories = [
    ["functions", step.namespace.functions],
    ["handles", step.namespace.handles],
    ["variables", step.namespace.variables],
  ] as const;
  return (
    <Grid columns="implicit" gap="normal" className="observability-diagnostic-card">
      <h4>{t("observability.stepDiagnostics.namespaceTitle")}</h4>
      <Grid columns="implicit" gap="tight" className="observability-diagnostic-rows">
        {categories.map(([key, category]) => (
          <Cluster wrap="nowrap" align="baseline" justify="space-between" className="perdura-text-metadata observability-diagnostic-row" key={key}>
            <span>{t(`observability.stepDiagnostics.${key}Label` as const)}</span>
            {category == null ? (
              <span className="is-absent">{t("observability.stepDiagnostics.notRecorded")}</span>
            ) : (
              <Grid as="span" columns="single" gap="tight" className="observability-diagnostic-size">
                <strong>
                  {t("observability.stepDiagnostics.countAndCharacters", {
                    characters: fmtNum(category.rendered_size.current.characters),
                    count: fmtNum(category.count),
                  })}
                </strong>
                <small>
                  {t("observability.stepDiagnostics.countDeltaAndCharacters", {
                    characters: signed(category.rendered_size.character_delta),
                    count: signed(category.count_delta),
                  })}
                </small>
              </Grid>
            )}
          </Cluster>
        ))}
      </Grid>
    </Grid>
  );
}

function MailboxSection({ step }: { step: ObservedStep }) {
  if (step.mailbox === null) {
    return (
      <Grid columns="implicit" gap="normal" className="observability-diagnostic-card">
        <h4>{t("observability.stepDiagnostics.mailboxTitle")}</h4>
        <Text as="p" role="supporting" className="observability-empty-note">
          {t("observability.stepDiagnostics.notRecorded")}
        </Text>
      </Grid>
    );
  }
  return (
    <Grid columns="implicit" gap="normal" className="observability-diagnostic-card">
      <h4>{t("observability.stepDiagnostics.mailboxTitle")}</h4>
      <Text as="p" role="supporting" className="observability-diagnostic-summary">
        {t("observability.stepDiagnostics.messageCounts", {
          messages: fmtNum(step.mailbox.message_count),
          source: fmtNum(step.mailbox.source_message_count),
        })}
      </Text>
      <Grid columns="implicit" gap="tight" className="observability-diagnostic-rows">
        {step.mailbox.meta == null ? null : (
          <DiagnosticRow
            label={t("observability.stepDiagnostics.metaLabel")}
            size={step.mailbox.meta}
          />
        )}
        {step.mailbox.data == null ? null : (
          <DiagnosticRow
            label={t("observability.stepDiagnostics.dataLabel")}
            size={step.mailbox.data}
          />
        )}
        {step.mailbox.guide == null ? null : (
          <DiagnosticRow
            label={t("observability.stepDiagnostics.guideLabel")}
            size={step.mailbox.guide}
          />
        )}
        <DiagnosticRow
          label={t("observability.stepDiagnostics.totalLabel")}
          size={step.mailbox.total}
        />
      </Grid>
    </Grid>
  );
}

function ToolSection({ step }: { step: ObservedStep }) {
  return (
    <Grid columns="implicit" gap="normal" className="observability-diagnostic-card">
      <h4>{t("observability.stepDiagnostics.toolsTitle")}</h4>
      {step.tools.by_name.length === 0 ? (
        <Text as="p" role="supporting" className="observability-empty-note">
          {t("observability.runDetail.noToolCalls")}
        </Text>
      ) : (
        <Grid columns="implicit" gap="tight" className="observability-diagnostic-rows">
          {step.tools.by_name.map((tool) => (
            <Cluster wrap="nowrap" align="baseline" justify="space-between" className="perdura-text-metadata observability-diagnostic-row" key={tool.name}>
              <code>{tool.name}</code>
              <span>
                {t("observability.stepDiagnostics.toolCounts", {
                  calls: fmtNum(tool.call_count),
                  failed: fmtNum(tool.failed_count),
                })}
              </span>
            </Cluster>
          ))}
        </Grid>
      )}
    </Grid>
  );
}

function FailureSection({ step }: { step: ObservedStep }) {
  const hasFailure =
    step.terminal.kind === "failed" ||
    step.terminal.kind === "error" ||
    step.tools.failed_count > 0 ||
    step.diagnostics.length > 0;
  if (!hasFailure) {
    return null;
  }
  return (
    <Grid columns="implicit" gap="normal" className="observability-diagnostic-card is-attention">
      <h4>
        <WarningOctagon size={15} weight="fill" />
        {t("observability.stepDiagnostics.failureTitle")}
      </h4>
      <Grid columns="implicit" gap="tight" className="observability-diagnostic-failure">
        <strong>{step.terminal.kind ?? t("observability.stepTable.running")}</strong>
        {step.terminal.error_category ? <code>{step.terminal.error_category}</code> : null}
        {step.terminal.error_summary ? <span>{step.terminal.error_summary}</span> : null}
        {step.terminal.error_location ? <small>{step.terminal.error_location}</small> : null}
        {step.diagnostics.map((diagnostic) => (
          <span key={diagnostic.diagnostic_id}>
            {t("observability.stepDiagnostics.diagnostic", {
              code: diagnostic.code,
              detail: diagnostic.summary,
              severity: diagnostic.severity,
            })}
            {diagnostic.provider ? (
              <small>
                {t("observability.stepDiagnostics.diagnosticProvider", {
                  provider: providerDisplayName(diagnostic.provider),
                })}
              </small>
            ) : null}
            {typeof diagnostic.delay_ms === "number" ? (
              <small>
                {t("observability.stepDiagnostics.diagnosticDelay", {
                  delay: fmtNum(diagnostic.delay_ms),
                })}
              </small>
            ) : null}
          </span>
        ))}
      </Grid>
    </Grid>
  );
}

export function RunStepDiagnostics({ step }: { step: ObservedStep }) {
  return (
    <Grid as="section" columns="single"
      aria-labelledby="observability-step-diagnostics-title"
      className="observability-step-diagnostics"
    >
      <Row gap="normal" className="observability-step-diagnostics-head">
        <div>
          <span className="kicker">{t("observability.stepDiagnostics.kicker")}</span>
          <h3 id="observability-step-diagnostics-title">
            {t("observability.stepDiagnostics.title", { step: stepNumber(step.step_seq) })}
          </h3>
        </div>
        <Inline as="span" align="center" className={`perdura-text-metadata perdura-text-semibold ${`observability-terminal is-${step.terminal.kind ?? "running"}`}`}>
          {step.terminal.kind ?? t("observability.stepTable.running")}
        </Inline>
      </Row>
      <Grid columns="implicit" gap="normal" className="observability-diagnostic-grid">
        <ContextSection step={step} />
        <NamespaceSection step={step} />
        <MailboxSection step={step} />
        <ToolSection step={step} />
        <FailureSection step={step} />
      </Grid>
    </Grid>
  );
}
