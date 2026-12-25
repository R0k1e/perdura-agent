import { Grid, Inline, Row } from "@/primitives/StyleUtilities";
import { CheckCircle, Plus } from "@phosphor-icons/react";
import { useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { SecretLocatorView, type SecretDecisionRequest, type SecretLocatorViewOutput } from "@/generated/ui/schemas";
import type { LocalizedSettingsDocument, LocalizedSettingsGroup } from "./settingsPresentation";
import type { ApiClient } from "@/infra/platform/apiClient";
import { t } from "@/infra/i18n/t";
import { FailureNote } from "@/infra/platform/failurePresentation";
import { queryKeys } from "@/infra/query/keys";
import { createMutationIntent } from "@/infra/platform/mutationIntent";
import { SettingsGroup, SettingsSectionFrame } from "@/primitives/settingsDisplay";
import { Button } from "@/primitives/Button";
import { useAction } from "@/primitives/useAction";
import { resolveSecretWriteTarget, decideSecretAtScope } from "./secretWrite";
import { findScopedField, scopeSourceLabel } from "./scopedFieldMetadata";
import { settingsGroupAnchorId } from "./settingsSearch";
import { presentScopedValue } from "@/primitives/scopedValuePresentation";
import { hint } from "@/primitives/tooltip";

function secretOriginLabel(row: SecretLocatorViewOutput): string {
  return row.origin == null ? scopeSourceLabel(row.source) : `${row.origin.context_id} @ ${row.origin.revision}`;
}

function secretStatus(row: SecretLocatorViewOutput): string {
  return presentScopedValue({
    effectiveValue: row.configured,
    formatValue: (value) => t(value === true ? "settings.secretsSection.configured" : "settings.secretsSection.notSet"),
    inheritedFrom: row.source,
    localValue: row.local_decision === "bind" ? row.configured : null,
  }).text;
}

/**
 * Keys and whether each is configured, never a value: the document does not
 * hold one. A frozen scope has no write target, so it offers no change at all.
 */
export function SecretsSection({
  api,
  connectionId,
  groups,
  readOnly,
  scopedSettingsDocument,
}: {
  api: ApiClient;
  connectionId: string;
  groups: readonly LocalizedSettingsGroup[];
  readOnly: boolean;
  scopedSettingsDocument: LocalizedSettingsDocument;
}) {
  const queryClient = useQueryClient();
  const writeTarget = readOnly ? null : resolveSecretWriteTarget(scopedSettingsDocument);
  const [addOpen, setAddOpen] = useState(false);
  const [draft, setDraft] = useState({ key: "", value: "" });
  const adding = useAction();
  const deciding = useAction();
  const rows = SecretLocatorView.array().safeParse(findScopedField(scopedSettingsDocument, "secrets.locators")?.effective_value).data ?? [];
  const addGroup = groups.find((group) => group.kind === "add-secret");
  const storedGroup = groups.find((group) => group.kind === "stored-secrets");
  if (addGroup === undefined || storedGroup === undefined) {
    throw new Error("SecretsSection requires add-secret and stored-secrets groups");
  }

  async function decide(key: string, request: SecretDecisionRequest) {
    if (writeTarget === null) return;
    await decideSecretAtScope(api, createMutationIntent({ target: writeTarget, key, request }));
    await queryClient.invalidateQueries({ queryKey: queryKeys.scopedSettings(connectionId) });
  }

  return (
    <SettingsSectionFrame>
      <SettingsGroup
        action={writeTarget === null ? undefined : (
          <Button
            aria-label={t("settings.secretsSection.addSecret")}
            aria-pressed={addOpen}
            onClick={() => setAddOpen((open) => !open)}
            {...hint(t("settings.secretsSection.addSecret"))}
            variant="icon"
          >
            <Plus size={16} />
          </Button>
        )}
        anchorId={settingsGroupAnchorId(storedGroup.id)}
        title={storedGroup.title}
      >
        {/* Settings search still names the add form as a group of its own. */}
        {writeTarget === null
          ? <p className="status-note">{t("settings.secretsSection.addUnavailableReadOnly")}</p>
          : <span id={settingsGroupAnchorId(addGroup.id)} tabIndex={-1} />}
        {!addOpen ? null : (
          <>
            <FailureNote failure={adding.failure} />
            <Grid columns="implicit" gap="normal" className="settings-kv-row">
              <input
                aria-label={t("settings.secretsSection.keyAriaLabel")}
                className="field"
                onChange={(event) => setDraft({ ...draft, key: event.currentTarget.value })}
                placeholder={t("settings.secretsSection.keyPlaceholder")}
                type="text"
                value={draft.key}
              />
              <input
                aria-label={t("settings.secretsSection.valueAriaLabel")}
                className="field"
                onChange={(event) => setDraft({ ...draft, value: event.currentTarget.value })}
                placeholder={t("settings.secretsSection.valuePlaceholder")}
                type="password"
                value={draft.value}
              />
              <Button
                disabled={adding.busy || draft.key.trim().length === 0 || draft.value.length === 0}
                onClick={() => {
                  void adding.run(async () => {
                    await decide(draft.key, { decision: "bind", value: draft.value });
                    setDraft({ key: "", value: "" });
                    setAddOpen(false);
                  });
                }}
                variant="primary"
              >
                {t(adding.busy ? "settings.secretsSection.adding" : "settings.secretsSection.addSecret")}
              </Button>
            </Grid>
          </>
        )}
        <FailureNote failure={deciding.failure} />
        {rows.length === 0 ? <p className="status-note">{t("settings.secretsSection.noSecrets")}</p> : null}
        {rows.map((row) => {
          const decision = writeTarget?.scope === "instance" || row.local_decision !== "inherit" ? "inherit" : "disable";
          return (
            <Row align="center" gap="normal" className="settings-list-row" key={row.key}>
              <Row align="center" gap="normal" className="settings-secret-main">
                <code className="field field--readonly field--nowrap settings-secret-key">{row.key}</code>
                <small className="badge badge--accent">{secretOriginLabel(row)}</small>
                <Inline as="span" align="center" gap="tight" className="perdura-text-metadata settings-secret-status">
                  <CheckCircle size={14} />
                  {secretStatus(row)}
                </Inline>
              </Row>
              {writeTarget === null ? null : (
                <Button disabled={deciding.busy} onClick={() => { void deciding.run(() => decide(row.key, { decision })); }}>
                  {t(writeTarget.scope === "instance"
                    ? "settings.secretsSection.deleteButton"
                    : decision === "inherit" ? "settings.secretsSection.inheritButton" : "settings.secretsSection.disableButton")}
                </Button>
              )}
            </Row>
          );
        })}
      </SettingsGroup>
    </SettingsSectionFrame>
  );
}
