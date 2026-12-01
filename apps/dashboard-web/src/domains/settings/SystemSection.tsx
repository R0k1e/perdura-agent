import { Grid, Row } from "@/primitives/StyleUtilities";
import type { ReactNode } from "react";
import { CopySimple } from "@phosphor-icons/react";
import type { LocalizedSettingsDocument, LocalizedSettingsField } from "./settingsPresentation";
import { SettingField } from "@/primitives/settingsDisplay";
import { SetupEntryBlock } from "@/domains/setup/SetupEntryBlock";
import { t } from "@/infra/i18n/t";
import { Button } from "@/primitives/Button";
import { HealthItemExtrasContext } from "@/primitives/HealthItemList";
import { useCopyToClipboard } from "@/primitives/useCopyToClipboard";
import { settingsFieldAnchorId } from "./settingsSearch";
import { whenTruncated } from "@/primitives/tooltip";

type SettingsGroupIdentity = {
  anchorId: string;
  title: string;
};

/**
 * The health check each system path is evidence for. A path is read beside the
 * check that reads it, never as a list a person matches to cards by hand.
 */
const PATH_HEALTH_ITEM: Readonly<Record<string, string>> = {
  "system.instance_dir": "instance.dir",
  "system.config_path": "config.readable",
  "system.repo_root": "default_config.readable",
};

/**
 * Shows each system path, with a copy control, inside the health card it
 * belongs to. The group keeps its anchor so search still lands here.
 */
export function SystemPathsInHealthCards({
  anchorId,
  children,
  document,
}: {
  anchorId: string;
  children: ReactNode;
  document: LocalizedSettingsDocument | null;
}) {
  const fields = document === null ? [] : systemPathFields(document);
  const extras = (itemId: string) => {
    const rows = fields.filter((field) => PATH_HEALTH_ITEM[field.key] === itemId);
    return rows.length === 0 ? null : <Grid columns="implicit" gap="tight" className="health-item-paths">
      {rows.map((field) => (
        <SettingField anchorId={settingsFieldAnchorId(field.key)} key={field.key} label={field.title}>
          <SystemPathValue value={typeof field.effective_value === "string" ? field.effective_value : field.effective_value == null ? "—" : String(field.effective_value)} />
        </SettingField>
      ))}
    </Grid>;
  };
  return <HealthItemExtrasContext value={fields.length === 0 ? null : extras}>
    {document === null ? null : <span id={anchorId} tabIndex={-1} />}
    {children}
  </HealthItemExtrasContext>;
}

function SystemPathValue({ value }: { value: string }) {
  const { copied, copy } = useCopyToClipboard();
  return <Row align="center" gap="normal" className="settings-path-value">
    <code {...whenTruncated()}>{value}</code>
    <Button aria-label={t("primitives.settingsDisplay.copyValueButton", { label: value })} onClick={() => copy(value)} variant="secondary"><CopySimple aria-hidden="true" size={15} />{t(copied ? "settings.backendSection.access.copied" : "settings.backendSection.access.copy")}</Button>
  </Row>;
}

export function SystemSetupGroup({ anchorId }: SettingsGroupIdentity) {
  return <SetupEntryBlock anchorId={anchorId} />;
}

function systemPathFields(
  document: LocalizedSettingsDocument,
): LocalizedSettingsField[] {
  return document.fields.filter(
    (field) => field.section === "system" && field.control_kind === "path",
  );
}
