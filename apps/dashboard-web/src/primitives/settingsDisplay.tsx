import { Cluster, Grid, Text } from "@/primitives/StyleUtilities";
import { CopySimple } from "@phosphor-icons/react";
import type { ReactNode } from "react";
import { t } from "@/infra/i18n/t";
import { Button } from "@/primitives/Button";
import { HelpMark } from "@/primitives/HelpMark";
import { useCopyToClipboard } from "@/primitives/useCopyToClipboard";

export function SettingsSectionFrame({ children }: { children: ReactNode }) {
  return (
    <Grid as="section" columns="single" gap="normal" className="pane-section settings-section">
      <div className="settings-section-body">
        <Grid columns="single" gap="loose" className="settings-row-stack">{children}</Grid>
      </div>
    </Grid>
  );
}

export function SettingsGroup({
  action,
  anchorId,
  children,
  description,
  help,
  title,
}: {
  action?: ReactNode;
  anchorId?: string;
  children: ReactNode;
  description?: ReactNode;
  /** What the group means, behind a help mark. */
  help?: string;
  title: string;
}) {
  return (
    <Grid as="section" columns="single" gap="normal" className="settings-group">
      <Cluster wrap="nowrap" align="baseline" justify="space-between" gap="loose" className="settings-group-head">
        <Grid columns="single" gap="tight" className="settings-group-head-copy">
          <Cluster wrap="nowrap" gap="tight" className="settings-group-title">
            <h2 id={anchorId} tabIndex={anchorId === undefined ? undefined : -1}>{title}</h2>
            <HelpMark text={help} />
          </Cluster>
          {description === undefined ? null : <Text as="div" role="supporting" className="settings-group-description">{description}</Text>}
        </Grid>
        {action ? <div className="settings-group-head-action">{action}</div> : null}
      </Cluster>
      <Grid columns="implicit" gap="tight" className="settings-group-body">{children}</Grid>
    </Grid>
  );
}

/**
 * The single row geometry for every Settings surface: one label column and one
 * content column. Groups that are not backed by a configuration field (setup
 * entry, update state, connections) render through this directly; configuration
 * fields go through `SettingField`, which adds the config-key affordance and
 * helper line on top of the same row.
 */
export function SettingsRow({
  anchorId,
  children,
  className = "setting-row",
  description,
  help,
  label,
}: {
  anchorId?: string;
  children: ReactNode;
  className?: string;
  description?: string;
  /** What the setting means, behind a help mark; no mark without text. */
  help?: string;
  label: string;
}) {
  const describedById = anchorId === undefined ? undefined : `${anchorId}-description`;
  return (
    <div className={className}>
      <Grid columns="single" gap="tight" className="setting-row-label">
        <Cluster as="span" wrap="nowrap" gap="0" className="setting-row-title">
          <strong id={anchorId} tabIndex={anchorId === undefined ? undefined : -1}>{label}</strong>
          {help ? <>
            <HelpMark className="setting-row-help" text={help} />
            <span className="sr-only" id={describedById}>{help}</span>
          </> : null}
        </Cluster>
        {description ? <Text role="prose" tone="secondary" id={help ? undefined : describedById} className="settings-inline-note">{description}</Text> : null}
      </Grid>
      <div className="setting-control">{children}</div>
    </div>
  );
}

/**
 * A configuration field: label and description on the left and the control on
 * the right, on one line at every width. A field whose declaration depends on
 * another is indented beneath it.
 */
export function SettingField({
  anchorId,
  children,
  dependent = false,
  description,
  help,
  label,
}: {
  children: ReactNode;
  anchorId?: string;
  dependent?: boolean;
  description?: string;
  help?: string;
  label: string;
}) {
  return (
    <SettingsRow anchorId={anchorId} className={dependent ? "setting-row setting-row--field is-dependent" : "setting-row setting-row--field"} description={description} help={help} label={label}>
      {children}
    </SettingsRow>
  );
}

export function ReadonlyPanel({
  label,
  value,
}: {
  label: string;
  value: string;
}) {
  const { copied, copy } = useCopyToClipboard();

  return (
    <div className="readonly-text-panel">
      <Button
        aria-label={t("primitives.settingsDisplay.copyValueButton", { label })}
        className={`readonly-text-panel-copy${copied ? " is-copied" : ""}`}
        onClick={() => copy(value)}
        variant="row"
      >
        <CopySimple size={15} />
      </Button>
      <Text as="pre" role="label" tone="loud" className="settings-json-block">{value}</Text>
    </div>
  );
}
