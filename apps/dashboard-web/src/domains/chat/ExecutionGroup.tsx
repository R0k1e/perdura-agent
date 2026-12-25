import { Row, Text } from "@/primitives/StyleUtilities";
import { t } from "@/infra/i18n/t";
import { Button } from "@/primitives/Button";
import { DisclosureCaret } from "@/primitives/DisclosureCaret";

export type ExecutionGroupStatus = "ok" | "bad";

export function executionGroupStatus(anyFailed: boolean): ExecutionGroupStatus {
  return anyFailed ? "bad" : "ok";
}

export function ExecutionGroupStatusIcon({ status }: { status: ExecutionGroupStatus }) {
  return (
    <Row as="span" align="center" aria-hidden="true" className={`step-group-status is-${status}`}>
      {status === "bad" ? "✗" : "✓"}
    </Row>
  );
}

/**
 * The header of a contiguous group of CodeRuns between messages: aggregate
 * status, count, server-supplied duration/timestamp meta, and one control
 * (click or Enter/Space) that opens and closes the group. Collapsed by default.
 */
export function ExecutionGroupHead({
  className,
  count,
  metaText,
  onToggle,
  open,
  status,
}: {
  className?: string;
  count: number;
  metaText: string;
  onToggle: () => void;
  open: boolean;
  status: ExecutionGroupStatus;
}) {
  const resolvedClassName = className ? `step-group ${className}` : "step-group";
  return (
    <div className={open ? `${resolvedClassName} is-open` : resolvedClassName}>
      <Button
        aria-expanded={open}
        className="step-group-head"
        onClick={onToggle}
        variant="row"
      >
        <DisclosureCaret open={open} />
        <ExecutionGroupStatusIcon status={status} />
        <Text role="label" tone="loud" className="step-group-title">
          {t("chat.flow.codeRun.executionCluster", { count })}
        </Text>
        <span className="step-group-spacer" />
        <Text role="metadata" className="step-group-meta">{metaText}</Text>
      </Button>
    </div>
  );
}
