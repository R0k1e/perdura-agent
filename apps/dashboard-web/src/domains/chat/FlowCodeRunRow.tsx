import { Inline } from "@/primitives/StyleUtilities";
import { formatMeasuredWallTime } from "@/domains/workbench/format";
import { t, type TranslationKey } from "@/infra/i18n/t";
import { Button } from "@/primitives/Button";
import { Clock, Code, EnvelopeSimple } from "@phosphor-icons/react";
import { FlowRowAffordance } from "./FlowRowAffordance";
import type { ChannelFlowCodeRunRow, CodeRunChangeClass } from "./flowRow";

const FAILED_CODE_RUN_STATUSES: ReadonlySet<string> = new Set(["failed", "interrupted"]);
const ACTIVE_CODE_RUN_STATUSES: ReadonlySet<string> = new Set(["queued", "running"]);

const CHANGE_CLASS_TRANSLATION_KEY: Readonly<Record<CodeRunChangeClass, TranslationKey>> = {
  variables: "chat.flow.codeRun.changeClass.variables",
  functions: "chat.flow.codeRun.changeClass.functions",
  handles: "chat.flow.codeRun.changeClass.handles",
  operations: "chat.flow.codeRun.changeClass.operations",
};

const CHANGE_CLASS_CHIP_KIND: Readonly<Record<CodeRunChangeClass, "add" | "hnd" | "op">> = {
  variables: "add",
  functions: "add",
  handles: "hnd",
  operations: "op",
};

function FoldedCodeRunsRow({ row }: { row: Extract<ChannelFlowCodeRunRow, { folded: true }> }) {
  return (
    <div className="fold" data-flow-row-kind="code_run">
      <span>
        {t("chat.flow.codeRun.foldedCodeRuns", { count: row.foldedCodeRunCount })}
      </span>
      <span aria-hidden="true" className="ln" />
    </div>
  );
}

function wakeOriginInfo(row: Extract<ChannelFlowCodeRunRow, { folded: false }>): {
  key: "message" | "subscription" | "code";
  label: string;
} {
  if (row.wakeKind === "message") {
    return { key: "message", label: t("chat.flow.codeRun.wake.message") };
  }
  if (row.wakeKind === "subscription" || (row.wakeKind == null && row.origin === "subscription")) {
    return { key: "subscription", label: t("chat.flow.codeRun.wake.subscription") };
  }
  return { key: "code", label: t("chat.flow.codeRun.wake.code") };
}

function CodeRunDetailRow({
  row,
  onOpenDetail,
  connectsToNextRow,
}: {
  row: Extract<ChannelFlowCodeRunRow, { folded: false }>;
  onOpenDetail?: () => void;
  connectsToNextRow: boolean;
}) {
  const failed = FAILED_CODE_RUN_STATUSES.has(row.status);
  const running = ACTIVE_CODE_RUN_STATUSES.has(row.status);
  const markClass = failed ? "fail" : running ? "now" : "done";
  const markGlyph = markClass === "fail" ? "✕" : markClass === "now" ? "◐" : "✓";
  const sideEffect = row.changes.some((change) => change.changeClass === "operations");
  const wake = wakeOriginInfo(row);
  // Recorded title or explicit absence — never promote headCallLabel into the headline.
  const headline = row.title ?? t("chat.flow.codeRun.notRecorded");
  const className = `fs ${markClass}${sideEffect ? " sideeffect" : ""}`;
  const body = (
    <>
      <span aria-hidden="true" className={`fm ${markClass}`}>
        {markGlyph}
      </span>
      <span className="ft">
        <span className="fline">
          <Inline
            as="span"
            align="center"
            justify="center"
            aria-label={wake.label}
            className="flow-step-origin"
            data-code-run-origin={wake.key}
          >
            {wake.key === "message" ? (
              <EnvelopeSimple size={14} />
            ) : wake.key === "subscription" ? (
              <Clock size={14} />
            ) : (
              <Code size={14} />
            )}
          </Inline>
          <span className="fint" data-headline-absent={row.title === null ? "true" : undefined}>
            {headline}
          </span>
          {row.headCallLabel === null ? null : <code className="fcall">{row.headCallLabel}</code>}
        </span>
        {row.changes.length === 0 && row.namespaceChangesRecorded ? null : (
          <span className="dl">
            {row.changes.map((change) => (
              <b
                className={CHANGE_CLASS_CHIP_KIND[change.changeClass]}
                data-change-class={change.changeClass}
                data-external-effect={change.changeClass === "operations" ? "true" : undefined}
                key={change.changeClass}
              >
                {t(CHANGE_CLASS_TRANSLATION_KEY[change.changeClass])}
                {" · "}
                {change.count}
              </b>
            ))}
            {row.namespaceChangesRecorded ? null : (
              <b className="unrecorded" data-change-class="unrecorded">
                {t("chat.flow.codeRun.changeClass.unrecorded")}
              </b>
            )}
          </span>
        )}
      </span>
      <span className="fr">
        <span className="frt">{row.sentAtLabel}</span>
        {row.executionMs === null ? null : (
          <span className="frt">{formatMeasuredWallTime(row.executionMs)}</span>
        )}
        {onOpenDetail === undefined ? null : (
          <FlowRowAffordance label={t("chat.flow.codeRun.openDetailAffordance")} />
        )}
      </span>
    </>
  );
  if (onOpenDetail === undefined) {
    return (
      <div
        className={className}
        data-flow-row-kind="code_run"
        data-code-run-connects-to-next={connectsToNextRow ? "true" : undefined}
        data-code-run-failed={failed ? "true" : undefined}
      >
        {body}
      </div>
    );
  }
  return (
    <Button
      className={className}
      data-flow-row-kind="code_run"
      data-code-run-connects-to-next={connectsToNextRow ? "true" : undefined}
      data-code-run-failed={failed ? "true" : undefined}
      onClick={onOpenDetail}
      variant="row"
    >
      {body}
    </Button>
  );
}

export function FlowCodeRunRow({
  row,
  onOpenDetail,
  connectsToNextRow = false,
}: {
  row: ChannelFlowCodeRunRow;
  onOpenDetail?: () => void;
  connectsToNextRow?: boolean;
}) {
  if (row.folded) {
    return <FoldedCodeRunsRow row={row} />;
  }
  return (
    <CodeRunDetailRow
      connectsToNextRow={connectsToNextRow}
      onOpenDetail={onOpenDetail}
      row={row}
    />
  );
}
