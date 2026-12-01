import { Grid, Inline, Row } from "@/primitives/StyleUtilities";
import { CheckCircle, Plus } from "@phosphor-icons/react";
import { useState } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { ContextRevision, type ContextRevisionOutput, type ConfigValueSource } from "@/generated/ui/schemas";
import type { LocalizedSettingsDocument, LocalizedSettingsGroup } from "./settingsPresentation";
import type { ApiClient } from "@/infra/platform/apiClient";
import { t } from "@/infra/i18n/t";
import { FailureNote } from "@/infra/platform/failurePresentation";
import {
  createMutationIntent,
  type MutationIntent,
} from "@/infra/platform/mutationIntent";
import {
  SettingsGroup,
  SettingsSectionFrame,
} from "@/primitives/settingsDisplay";
import { Button } from "@/primitives/Button";
import {
  resolveSecretWriteTarget,
  decideSecretAtScope,
  type SecretWriteTarget,
} from "./secretWrite";
import {
  findScopedField,
  scopeSourceLabel,
} from "./scopedFieldMetadata";
import { settingsGroupAnchorId } from "./settingsSearch";
import { presentScopedValue } from "@/primitives/scopedValuePresentation";
import { hint } from "@/primitives/tooltip";

type SecretLocatorRecord = {
  key: string;
  origin: ContextRevisionOutput | null;
  configured: boolean;
  source: ConfigValueSource;
  local_decision: "bind" | "disable" | "inherit";
};

type SecretRow = SecretLocatorRecord & {
  ownedByScope: boolean;
};

function secretOriginLabel(row: SecretRow): string {
  return row.origin === null ? scopeSourceLabel(row.source) : `${row.origin.context_id} @ ${row.origin.revision}`;
}

function secretStatusPresentation(row: SecretRow): string {
  return presentScopedValue({
    effectiveValue: row.configured,
    formatValue: (value) =>
      value === true
        ? t("settings.secretsSection.configured")
        : t("settings.secretsSection.notSet"),
    inheritedFrom: row.source,
    localValue: row.local_decision === "bind" ? row.configured : null,
  }).text;
}

/**
 * Two surfaces, one per capability, chosen before any hook runs: the editor owns the
 * add form and the per-key delete, the summary owns neither. Splitting them here is
 * what makes "no write mutation exists on the read-only surface" true of the component
 * tree rather than only of the rendered markup.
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
  if (readOnly) {
    return (
      <SecretsSummary groups={groups} scopedSettingsDocument={scopedSettingsDocument} />
    );
  }
  return <SecretsEditor api={api} connectionId={connectionId} groups={groups} scopedSettingsDocument={scopedSettingsDocument} />;
}

/**
 * Keys and whether each is configured — never a value. The stored value is not in the
 * document to begin with; this surface would have nothing to echo even if it tried.
 *
 * Read-only means no add capability at all, so there is no separate add-secret
 * heading — that group's explanation now prints as a note inside the one
 * merged group instead, matching the editor's merge of both backend groups
 * into the single list the reader sees.
 */
function SecretsSummary({
  groups,
  scopedSettingsDocument,
}: {
  groups: readonly LocalizedSettingsGroup[];
  scopedSettingsDocument: LocalizedSettingsDocument | null;
}) {
  const secretLocatorsField =
    scopedSettingsDocument === null
      ? null
      : findScopedField(scopedSettingsDocument, "secrets.locators");
  const localKeys = new Set(
    secretLocatorRecords(secretLocatorsField, "local").map((locator) => locator.key),
  );
  const secretRows = secretLocatorRecords(secretLocatorsField, "effective").map(
    (locator) => ({ ...locator, ownedByScope: localKeys.has(locator.key) }),
  );
  const storedGroup = groups.find((group) => group.kind === "stored-secrets");
  if (storedGroup === undefined) {
    throw new Error("SecretsSummary requires a stored-secrets group");
  }
  if (scopedSettingsDocument === null) {
    return (
      <SettingsSectionFrame>
        <p className="status-note">{t("settings.secretsSection.scopedUnavailable")}</p>
      </SettingsSectionFrame>
    );
  }
  return (
    <SettingsSectionFrame>
      <SettingsGroup
        anchorId={settingsGroupAnchorId(storedGroup.id)}
        title={storedGroup.title}
      >
        <p className="status-note">{t("settings.secretsSection.addUnavailableReadOnly")}</p>
        {secretRows.length === 0 ? (
          <p className="status-note">{t("settings.secretsSection.noSecrets")}</p>
        ) : null}
        {secretRows.map((row) => (
          <Row align="center" gap="normal" className="settings-list-row" key={row.key}>
            <Row align="center" gap="normal" className="settings-secret-main">
              <code className="field field--readonly field--nowrap settings-secret-key">
                {row.key}
              </code>
              <small className="badge badge--accent">{secretOriginLabel(row)}</small>
              <Inline as="span" align="center" gap="tight" className="perdura-text-metadata settings-secret-status">
                <CheckCircle size={14} />
                {secretStatusPresentation(row)}
              </Inline>
            </Row>
          </Row>
        ))}
      </SettingsGroup>
    </SettingsSectionFrame>
  );
}

function SecretsEditor({
  api,
  connectionId,
  scopedSettingsDocument,
  groups,
}: {
  api: ApiClient;
  connectionId: string;
  scopedSettingsDocument: LocalizedSettingsDocument;
  groups: readonly LocalizedSettingsGroup[];
}) {
  const queryClient = useQueryClient();
  const [isAddOpen, setIsAddOpen] = useState(false);
  const [draftKey, setDraftKey] = useState("");
  const [draftValue, setDraftValue] = useState("");
  const [saveError, setSaveError] = useState<unknown>(null);
  const [deleteError, setDeleteError] = useState<unknown>(null);
  const writeTarget = resolveSecretWriteTarget(scopedSettingsDocument);
  const secretLocatorsField =
    scopedSettingsDocument === null
      ? null
      : findScopedField(scopedSettingsDocument, "secrets.locators");
  const localKeys = new Set(
    secretLocatorRecords(secretLocatorsField, "local").map(
      (locator) => locator.key,
    ),
  );
  const secretRows = secretLocatorRecords(secretLocatorsField, "effective").map(
    (locator) => ({ ...locator, ownedByScope: localKeys.has(locator.key) }),
  );
  const addGroup = groups.find((group) => group.kind === "add-secret");
  const storedGroup = groups.find((group) => group.kind === "stored-secrets");
  const writeSecretMutation = useMutation({
    mutationFn: (
      intent: MutationIntent<{
        target: SecretWriteTarget;
        key: string;
        value: string;
      }>,
    ) => decideSecretAtScope(api, { ...intent, request: { decision: "bind", value: intent.value } }),
    onSuccess: async () => {
      setDraftKey("");
      setDraftValue("");
      setIsAddOpen(false);
      await invalidateScopedSettings(queryClient, connectionId);
    },
  });
  const deleteSecretMutation = useMutation({
    mutationFn: (
      intent: MutationIntent<{ target: SecretWriteTarget; key: string }>,
    ) => decideSecretAtScope(api, { ...intent, request: { decision: "inherit" } }),
    onSuccess: async () => {
      await invalidateScopedSettings(queryClient, connectionId);
    },
  });
  const decisionMutation = useMutation({
    mutationFn: (
      intent: MutationIntent<{
        target: SecretWriteTarget;
        key: string;
        decision: "disable" | "inherit";
      }>,
    ) => decideSecretAtScope(api, { ...intent, request: { decision: intent.decision } }),
    onSuccess: async () => {
      await invalidateScopedSettings(queryClient, connectionId);
    },
  });

  async function handleSubmit() {
    setSaveError(null);
    try {
      await writeSecretMutation.mutateAsync(
        createMutationIntent({
          target: writeTarget,
          key: draftKey,
          value: draftValue,
        }),
      );
    } catch (caught) {
      setSaveError(caught);
    }
  }

  async function handleDelete(key: string) {
    setDeleteError(null);
    try {
      await deleteSecretMutation.mutateAsync(
        createMutationIntent({ target: writeTarget, key }),
      );
    } catch (caught) {
      setDeleteError(caught);
    }
  }

  async function handleDecision(
    key: string,
    decision: "disable" | "inherit",
  ) {
    setDeleteError(null);
    try {
      await decisionMutation.mutateAsync(
        createMutationIntent({ target: writeTarget, key, decision }),
      );
    } catch (caught) {
      setDeleteError(caught);
    }
  }

  if (addGroup === undefined || storedGroup === undefined) {
    throw new Error("SecretsSection requires add-secret and stored-secrets groups");
  }

  return (
    <SettingsSectionFrame>
      {scopedSettingsDocument !== null ? (
        <SettingsGroup
          action={
            <Button
              aria-label={t("settings.secretsSection.addSecret")}
              aria-pressed={isAddOpen}
              onClick={() => setIsAddOpen((open) => !open)}
              {...hint(t("settings.secretsSection.addSecret"))}
              variant="icon"
            >
              <Plus size={16} />
            </Button>
          }
          anchorId={settingsGroupAnchorId(storedGroup.id)}
          title={storedGroup.title}
        >
          {/* The backend still reports "add-secret" as its own settings group
              (for settings search / anchor navigation), but the add form now
              lives inside the merged list rather than under a heading of its
              own — this marker keeps that group's anchor id resolvable. */}
          <span id={settingsGroupAnchorId(addGroup.id)} tabIndex={-1} />
          {isAddOpen ? (
            <>
              <FailureNote failure={saveError} />
              <Grid columns="implicit" gap="normal" className="settings-kv-row">
                <input
                  aria-label={t("settings.secretsSection.keyAriaLabel")}
                  className="field"
                  onChange={(event) => setDraftKey(event.currentTarget.value)}
                  placeholder={t("settings.secretsSection.keyPlaceholder")}
                  type="text"
                  value={draftKey}
                />
                <input
                  aria-label={t("settings.secretsSection.valueAriaLabel")}
                  className="field"
                  onChange={(event) => setDraftValue(event.currentTarget.value)}
                  placeholder={t("settings.secretsSection.valuePlaceholder")}
                  type="password"
                  value={draftValue}
                />
                <Button
                  disabled={
                    writeSecretMutation.isPending
                    || draftKey.trim().length === 0
                    || draftValue.length === 0
                  }
                  onClick={() => {
                    void handleSubmit();
                  }}
                  variant="primary"
                >
                  {writeSecretMutation.isPending
                    ? t("settings.secretsSection.adding")
                    : t("settings.secretsSection.addSecret")}
                </Button>
              </Grid>
            </>
          ) : null}
          <FailureNote failure={deleteError} />
          {secretRows.length === 0 ? (
            <p className="status-note">{t("settings.secretsSection.noSecrets")}</p>
          ) : null}
          {secretRows.map((row) => (
            <Row align="center" gap="normal" className="settings-list-row" key={row.key}>
              <Row align="center" gap="normal" className="settings-secret-main">
                <code className="field field--readonly field--nowrap settings-secret-key">
                  {row.key}
                </code>
                <small className="badge badge--accent">
                  {secretOriginLabel(row)}
                </small>
                <Inline as="span" align="center" gap="tight" className="perdura-text-metadata settings-secret-status">
                  <CheckCircle size={14} />
                  {secretStatusPresentation(row)}
                </Inline>
              </Row>
              {writeTarget.scope === "instance" ? (
                <Button
                  disabled={deleteSecretMutation.isPending || decisionMutation.isPending}
                  onClick={() => {
                    void handleDelete(row.key);
                  }}
                >
                  {t("settings.secretsSection.deleteButton")}
                </Button>
              ) : row.local_decision === "disable" || row.local_decision === "bind" ? (
                <Button
                  disabled={decisionMutation.isPending}
                  onClick={() => {
                    void handleDecision(row.key, "inherit");
                  }}
                >
                  {t("settings.secretsSection.inheritButton")}
                </Button>
              ) : (
                <Button
                  disabled={decisionMutation.isPending}
                  onClick={() => {
                    void handleDecision(row.key, "disable");
                  }}
                >
                  {t("settings.secretsSection.disableButton")}
                </Button>
              )}
            </Row>
          ))}
        </SettingsGroup>
      ) : (
        <p className="status-note">{t("settings.secretsSection.scopedUnavailable")}</p>
      )}
    </SettingsSectionFrame>
  );
}

type SecretLocatorValueSource = "local" | "effective";

function secretLocatorRecords(
  field: ReturnType<typeof findScopedField>,
  valueSource: SecretLocatorValueSource,
): SecretLocatorRecord[] {
  const rawValue =
    valueSource === "local" ? field?.local_value : field?.effective_value;
  if (!Array.isArray(rawValue)) {
    return [];
  }
  return rawValue.flatMap((item) => {
    if (!isRecord(item)) {
      return [];
    }
    const key = item.key;
    const configured = item.configured;
    const source = item.source;
    const localDecision = item.local_decision ?? "inherit";
    if (
      typeof key !== "string"
      || typeof configured !== "boolean"
      || !isConfigValueSource(source)
      || !isSecretLocalDecision(localDecision)
    ) {
      return [];
    }
    const parsedOrigin = ContextRevision.safeParse(item.origin);
    return [{ key, configured, source, local_decision: localDecision, origin: parsedOrigin.success ? parsedOrigin.data : null }];
  });
}

function isSecretLocalDecision(value: unknown): value is SecretRow["local_decision"] {
  return value === "bind" || value === "disable" || value === "inherit";
}

function isConfigValueSource(value: unknown): value is ConfigValueSource {
  return (
    value === "builtin"
    || value === "instance"
    || value === "context"
  );
}

async function invalidateScopedSettings(
  queryClient: ReturnType<typeof useQueryClient>,
  connectionId: string,
) {
  await queryClient.invalidateQueries({
    queryKey: ["settings", "scoped", connectionId],
  });
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}
