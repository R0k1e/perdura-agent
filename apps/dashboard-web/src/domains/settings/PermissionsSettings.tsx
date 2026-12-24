import { Grid, Inline } from "@/primitives/StyleUtilities";
import type { ApprovalPolicy, DashboardSettingsFieldKey, EscalationKind, SandboxMode, ScopedSettingsPatch } from "@/generated/ui/schemas";
import { t, type TranslationKey } from "@/infra/i18n/t";
import { useBackendSectionQuery } from "@/infra/query/backendSectionQuery";
import { Button } from "@/primitives/Button";
import { SettingField, SettingsGroup } from "@/primitives/settingsDisplay";
import { SandboxNotice } from "@/shell/SandboxNotice";
import { ExecutionEnvironment } from "./ExecutionEnvironment";
import { useImmediateSettingsSave } from "./SettingsDraftRecovery";
import { FieldControl } from "./settingsControls";
import type { LocalizedSettingsDocument } from "./settingsPresentation";

const PRESETS = [
  { id: "auto", sandbox: "workspace-write", approval: "on-request", label: "settings.permissions.presets.auto" },
  { id: "read-only", sandbox: "read-only", approval: "on-request", label: "settings.permissions.presets.readOnly" },
  { id: "unattended", sandbox: "workspace-write", approval: "never", label: "settings.permissions.presets.unattended" },
  { id: "full-access", sandbox: "full-access", approval: "never", label: "settings.permissions.presets.fullAccess" },
] as const satisfies readonly { id: string; sandbox: SandboxMode; approval: ApprovalPolicy; label: TranslationKey }[];

export type PermissionPresetId = (typeof PRESETS)[number]["id"];

export function permissionPresetId(sandbox: string, approval: string): PermissionPresetId | null {
  return PRESETS.find((preset) => preset.sandbox === sandbox && preset.approval === approval)?.id ?? null;
}

function sandboxLabel(sandbox: string): string {
  if (sandbox === "read-only") return t("settings.permissions.sandbox.readOnly");
  if (sandbox === "workspace-write") return t("settings.permissions.sandbox.workspaceWrite");
  if (sandbox === "full-access") return t("settings.permissions.sandbox.fullAccess");
  return sandbox;
}

function approvalLabel(approval: string): string {
  if (approval === "on-request") return t("settings.permissions.approval.onRequest");
  if (approval === "never") return t("settings.permissions.approval.never");
  return approval;
}

function fieldValue(document: LocalizedSettingsDocument, key: DashboardSettingsFieldKey): unknown {
  return document.fields.find((field) => field.key === key)?.effective_value;
}

function asString(value: unknown, fallback: string): string {
  return typeof value === "string" && value.length > 0 ? value : fallback;
}

const ESCALATION_KINDS = ["write-outside", "read-protected", "shell-external", "plugin-change", "network"] as const satisfies readonly EscalationKind[];

type AllowEntry = { kind: EscalationKind; target: string };

function isEscalationKind(value: string): value is EscalationKind {
  return (ESCALATION_KINDS as readonly string[]).includes(value);
}

function allowEntries(value: unknown): AllowEntry[] {
  if (!Array.isArray(value)) return [];
  return value.flatMap((item) => {
    if (item === null || typeof item !== "object") return [];
    const kind = "kind" in item ? item.kind : undefined;
    const target = "target" in item ? item.target : undefined;
    return typeof kind === "string" && isEscalationKind(kind) && typeof target === "string" ? [{ kind, target }] : [];
  });
}

export function PermissionPresetChoices({
  sandbox,
  approval,
  disabled,
  onSelect,
}: {
  sandbox: string;
  approval: string;
  disabled: boolean;
  onSelect: (sandbox: SandboxMode, approval: ApprovalPolicy) => void;
}) {
  const selected = permissionPresetId(sandbox, approval);
  return (
    <Grid columns="implicit" gap="normal" className="permission-presets">
      <Inline gap="tight" className="settings-segments" role="radiogroup" aria-label={t("settings.permissions.title")}>
        {PRESETS.map((preset) => (
          <button
            aria-checked={selected === preset.id}
            className="settings-segment"
            disabled={disabled}
            key={preset.id}
            onClick={() => onSelect(preset.sandbox, preset.approval)}
            role="radio"
            type="button"
          >
            {t(preset.label)}
          </button>
        ))}
      </Inline>
      {selected === null ? (
        <p data-permission-pair="custom">
          <span>{t("settings.permissions.sandboxLabel")}</span>{" "}
          <strong>{sandboxLabel(sandbox)}</strong>
          <span>{t("settings.permissions.approvalLabel")}</span>{" "}
          <strong>{approvalLabel(approval)}</strong>
        </p>
      ) : null}
    </Grid>
  );
}

export function PermissionsSettings({
  document,
  onSave,
  readOnly,
}: {
  document: LocalizedSettingsDocument;
  onSave: (patch: ScopedSettingsPatch) => Promise<void> | void;
  readOnly: boolean;
}) {
  const sandbox = asString(fieldValue(document, "execution.sandbox"), "workspace-write");
  const approval = asString(fieldValue(document, "execution.approval"), "on-request");
  const network = fieldValue(document, "execution.network") !== false;
  const allows = allowEntries(fieldValue(document, "execution.always_allow"));
  const section = useBackendSectionQuery();
  const { save, note } = useImmediateSettingsSave(onSave);
  return (
    <>
      {note}
      <SandboxNotice sandbox={section.data?.diagnostics.sandbox} />
      <SettingsGroup help={t("settings.permissions.presetsHelp")} title={t("settings.permissions.title")}>
        <PermissionPresetChoices
          approval={approval}
          disabled={readOnly}
          onSelect={(nextSandbox, nextApproval) => {
            save({ execution: { sandbox: nextSandbox, approval: nextApproval } });
          }}
          sandbox={sandbox}
        />
        <SettingField
          help={t("settings.permissions.networkHelp")}
          label={t("settings.permissions.network")}
        >
          <FieldControl
            editable={!readOnly}
            kind="boolean"
            label={t("settings.permissions.network")}
            onChange={(next) => {
              save({ execution: { network: next === true } });
            }}
            value={network}
          />
        </SettingField>
      </SettingsGroup>
      <SettingsGroup help={t("settings.permissions.alwaysAllowHelp")} title={t("settings.permissions.alwaysAllow")}>
        {allows.length === 0 ? <p className="status-note">{t("settings.permissions.alwaysAllowEmpty")}</p> : (
          <Grid as="ul" columns="implicit" className="permission-allow-list">
            {allows.map((entry) => (
              <li key={`${entry.kind}:${entry.target}`}>
                <span>{t(`settings.permissions.escalationKind.${entry.kind}`)}</span>
                <code>{entry.target}</code>
                <Button
                  disabled={readOnly}
                  onClick={() => {
                    const alwaysAllow = allows.filter((item) => item.kind !== entry.kind || item.target !== entry.target);
                    save({ execution: { always_allow: alwaysAllow } });
                  }}
                  variant="ghost"
                >
                  {t("settings.permissions.revoke")}
                </Button>
              </li>
            ))}
          </Grid>
        )}
      </SettingsGroup>
      <ExecutionEnvironment readOnly={readOnly} />
    </>
  );
}
