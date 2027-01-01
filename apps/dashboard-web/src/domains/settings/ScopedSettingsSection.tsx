import { Grid, Inline, Row } from "@/primitives/StyleUtilities";
import { useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { Button } from "@/primitives/Button";
import { useNoticeStore } from "@/app/noticeStore";
import { RetryConfig, type ScopedSettingsPatch } from "@/generated/ui/schemas";
import type { LocalizedSettingsDocument, LocalizedSettingsField } from "./settingsPresentation";
import type { ScopedSettingsTarget } from "@/domains/settings/scopedSettingsTarget";
import { t } from "@/infra/i18n/t";
import { SettingField, SettingsGroup } from "@/primitives/settingsDisplay";
import type { TranslationKey } from "@/infra/i18n/t";
import { FieldControl } from "./settingsControls";
import { DisclosurePanel } from "@/primitives/DisclosurePanel";
import { tooltip } from "@/primitives/tooltip";
import { useAutoSave } from "./useAutoSave";
import { SettingsDraftRecovery, useSettingsDraftRecovery } from "./SettingsDraftRecovery";
import {
  buildScopedSettingsDraft,
  getByPath,
  scopedSettingsPatch,
  setByPath,
  type DraftRecord,
} from "./scopedSettingsState";
import {
  isRecord,
  ownerScopeResetOptionLabel,
  presentScopedFieldValue,
} from "./scopedFieldMetadata";
import { settingsFieldAnchorId } from "./settingsSearch";
import { presentScopedValue } from "@/primitives/scopedValuePresentation";
import { readConfiguredClientHost } from "@/app/env";
import type { InteractionSoundPort } from "@/infra/notifications/interactionNotifications";
import {
  createInteractionSoundPort,
  readInteractionNotificationSettingsAvailability,
  interactionPopupRecoveryGuide,
  openInteractionNotificationSettings,
  readInteractionPopupPermission,
  requestInteractionPopupPermission,
  type PopupPermissionState,
} from "@/infra/notifications/platformInteractionNotifications";

type PrimitiveControlKind =
  | "number"
  | "timezone"
  | "boolean";

const RETRY_CONTROLS = [
  { label: "settings.scopedSection.retryControls.maxAttempts", name: "max_attempts" },
  { label: "settings.scopedSection.retryControls.waitMin", name: "wait_min" },
  { label: "settings.scopedSection.retryControls.waitMax", name: "wait_max" },
  { label: "settings.scopedSection.retryControls.waitMultiplier", name: "wait_multiplier" },
] as const satisfies readonly { label: TranslationKey; name: keyof RetryConfig }[];

/** The value a boolean control renders: an explicit draft value, otherwise the effective one. */
function resolvedControlValue(field: LocalizedSettingsField, value: unknown): unknown {
  return value == null && field.control_kind === "boolean" ? field.effective_value : value;
}

const PRIMITIVE_CONTROL_KINDS: readonly PrimitiveControlKind[] = ["number", "timezone", "boolean"];

function controlKindFor(field: LocalizedSettingsField): PrimitiveControlKind | null {
  return PRIMITIVE_CONTROL_KINDS.find((kind) => kind === field.control_kind) ?? null;
}

function requiresRestart(field: LocalizedSettingsField): boolean {
  return isRecord(field.metadata) && field.metadata.restart_required === true;
}

const NOTIFICATION_FIELD_KEYS = ["notifications.interaction_popup_enabled", "notifications.interaction_sound_enabled"];

function isNotificationField(field: LocalizedSettingsField): boolean {
  return NOTIFICATION_FIELD_KEYS.includes(field.key);
}

function numberIn(retry: unknown, name: string): number | null {
  const value = isRecord(retry) ? retry[name] : null;
  return typeof value === "number" ? value : null;
}

function secretStatus(value: unknown): string | null {
  return value === null || value === undefined
    ? t("settings.readOnlySummary.secretNotConfigured")
    : t("settings.readOnlySummary.secretConfigured");
}

/** One changed retry number over what this scope sets, or what applies here. */
function withRetryNumber(draft: DraftRecord, field: LocalizedSettingsField, name: string, value: unknown): DraftRecord {
  const stated = RetryConfig.safeParse(getByPath(draft, field.key) ?? field.effective_value).data ?? RetryConfig.parse({});
  return setByPath(draft, field.key, { ...stated, [name]: Number(value) });
}

/**
 * `readOnly` turns the group into a summary: every field reports the value that
 * actually applies at this scope as plain text. It is not a disabled form — a disabled
 * control reads worse than the value it holds and invites clicks that do nothing — and
 * no draft, patch or save path exists while it is set.
 */
export function ScopedSettingsSection({
  anchorId,
  collapsed = false,
  compact = false,
  document,
  fieldKeys,
  groupTitle,
  leadingRow,
  onSave,
  readOnly,
  saveLabel,
  target,
}: {
  anchorId?: string;
  /** The group opens in place from its title and starts closed. */
  collapsed?: boolean;
  /**
   * One row per setting with no helper line. A field off behind its prerequisite
   * leaves the list, and a restart requirement is stated on the first row.
   */
  compact?: boolean;
  document: LocalizedSettingsDocument;
  fieldKeys: readonly string[];
  groupTitle?: string;
  /**
   * A row this section does not own, shown first inside the same group body so
   * it reads as one of the group's rows rather than as a section of its own.
   */
  leadingRow?: ReactNode;
  onSave: (patch: ScopedSettingsPatch) => Promise<void>;
  readOnly: boolean;
  saveLabel: string;
  target: ScopedSettingsTarget;
}) {
  const { pushFailureNotice } = useNoticeStore();
  const runtimeMode = readConfiguredClientHost();
  const soundPreview = useRef<InteractionSoundPort | null>(null);
  useEffect(() => () => {
    const ownedSound = soundPreview.current;
    soundPreview.current = null;
    void ownedSound?.dispose().catch((failure: unknown) => {
      pushFailureNotice(t("settings.notificationCapability.soundPreviewFailed"), failure);
    });
  }, [pushFailureNotice]);
  const baseline = useMemo(
    () => buildScopedSettingsDraft(document, fieldKeys),
    [document, fieldKeys],
  );
  const [draft, setDraft] = useState<DraftRecord>(baseline);
  const latestBaseline = useRef(baseline);
  latestBaseline.current = baseline;
  const recovery = useSettingsDraftRecovery();
  const [saveFailure, setSaveFailure] = useState<unknown>(null);
  const saveIntent = useRef(onSave);
  const edits = useRef(new Map<string, number>());
  const editVersion = useRef(0);
  function updateDraft(key: string, update: (current: DraftRecord) => DraftRecord) {
    if (edits.current.size === 0) saveIntent.current = onSave;
    edits.current.set(key, ++editVersion.current);
    setDraft(update);
  }
  const [popupCapability, setPopupCapability] = useState<
    PopupPermissionState | null
  >(null);
  const [popupBusy, setPopupBusy] = useState(false);
  const [rechecked, setRechecked] = useState(false);
  const [soundError, setSoundError] = useState(false);
  const [canOpenSettings, setCanOpenSettings] = useState(false);
  const [settingsNavigation, setSettingsNavigation] = useState<
    null | "pending" | "opened" | "unsupported" | "failed"
  >(null);

  useEffect(() => {
    setDraft((current) => {
      let rebased = baseline;
      for (const key of fieldKeys) {
        if (edits.current.has(key)) {
          rebased = setByPath(rebased, key, getByPath(current, key));
        }
      }
      return rebased;
    });
  }, [baseline, fieldKeys]);

  useEffect(() => {
    const hasNotificationField = document.fields.some(
      (field) => fieldKeys.includes(field.key) && (field.key === "notifications.interaction_popup_enabled"
        || field.key === "notifications.interaction_sound_enabled"),
    );
    if (!hasNotificationField) {
      setPopupCapability(null);
      return;
    }
    let active = true;
    function refreshPermission() {
      void readInteractionNotificationSettingsAvailability(runtimeMode)
        .then((settingsAvailable) => { if (active) setCanOpenSettings(settingsAvailable); });
      void readInteractionPopupPermission(runtimeMode)
        .then((permission) => { if (active) setPopupCapability(permission); })
        .catch((failure: unknown) => {
          if (!active) return;
          setPopupCapability("unavailable");
          pushFailureNotice(t("settings.notificationCapability.readFailed"), failure);
        });
    }
    refreshPermission();
    window.addEventListener("focus", refreshPermission);
    return () => {
      active = false;
      window.removeEventListener("focus", refreshPermission);
    };
  }, [document.fields, fieldKeys, pushFailureNotice, runtimeMode]);

  async function checkPopupPermission(request: boolean) {
    setPopupBusy(true);
    try {
      const permission = request ? requestInteractionPopupPermission(runtimeMode) : readInteractionPopupPermission(runtimeMode);
      const settingsAvailability = readInteractionNotificationSettingsAvailability(runtimeMode).then(setCanOpenSettings);
      setPopupCapability(await permission);
      setRechecked(!request);
      await settingsAvailability;
    } catch (failure: unknown) {
      setPopupCapability("unavailable");
      pushFailureNotice(t("settings.notificationCapability.readFailed"), failure);
    } finally { setPopupBusy(false); }
  }

  async function openSystemNotificationSettings() {
    setSettingsNavigation("pending");
    try {
      const result = await openInteractionNotificationSettings(runtimeMode);
      setSettingsNavigation(result.outcome);
    } catch {
      setSettingsNavigation("failed");
    }
  }

  const dirty = edits.current.size > 0;

  const [commitSignal, setCommitSignal] = useState(0);
  const bumpCommit = useCallback(() => setCommitSignal((n) => n + 1), []);

  async function saveDraft(save: (patch: ScopedSettingsPatch) => Promise<void>) {
    const dispatchedEdits = new Map(edits.current);
    const dispatchedBaseline = latestBaseline.current;
    try {
      await save(scopedSettingsPatch(draft, dispatchedEdits.keys()));
      for (const [key, version] of dispatchedEdits) {
        if (edits.current.get(key) === version) edits.current.delete(key);
      }
      setDraft((current) => {
        if (latestBaseline.current === dispatchedBaseline) return { ...current };
        let reconciled = latestBaseline.current;
        for (const key of edits.current.keys()) reconciled = setByPath(reconciled, key, getByPath(current, key));
        return reconciled;
      });
      setSaveFailure(null);
    } catch (caught) {
      setSaveFailure(caught);
      pushFailureNotice(t("settings.scopedSection.saveFailed", { label: saveLabel }), caught);
    }
  }
  useAutoSave(commitSignal, !readOnly && dirty && saveFailure === null, () => { void saveDraft(saveIntent.current); });

  // The group's own key order is the reading order.
  const visibleFields = fieldKeys.flatMap((key) => document.fields.filter(
    (field) => field.key === key && field.supported_scopes.includes(target.scope),
  ));
  const groupRequiresRestart = groupTitle !== undefined && !compact && visibleFields.length > 0 && visibleFields.every(requiresRestart);

  const fieldsByKey = new Map(document.fields.map((field) => [field.key, field] as const));
  // A field whose declaration depends on a boolean field is off while that
  // field is: the value this scope edits, else the one it inherits.
  function prerequisiteOff(field: LocalizedSettingsField): boolean {
    const prerequisite = field.depends_on == null ? undefined : fieldsByKey.get(field.depends_on);
    if (prerequisite === undefined) return false;
    const value = readOnly ? prerequisite.effective_value : getByPath(draft, prerequisite.key) ?? prerequisite.effective_value;
    return value !== true;
  }

  function fieldRestartNote(field: LocalizedSettingsField) {
    return !groupRequiresRestart && requiresRestart(field)
      ? <span className="perdura-text-metadata settings-tag" role="note" {...tooltip(t("settings.scopedSection.restartRequired"), "top")}>{t("settings.scopedSection.restartTag")}</span>
      : null;
  }

  function renderFieldNodes(fieldsToRender: readonly LocalizedSettingsField[]) {
    let notificationGateRendered = false;
    return fieldsToRender.map((field) => {
      if (compact && prerequisiteOff(field)) return null;
      if (isNotificationField(field) && !readOnly) {
        if (notificationGateRendered) return null;
        notificationGateRendered = true;
        const needsRecovery = popupCapability === "denied" || popupCapability === "unavailable";
        const stillBlocked = rechecked && !popupBusy && needsRecovery;
        const canAuthorize = popupCapability === null || popupCapability === "prompt"
          || (popupCapability === "denied" && runtimeMode !== "web-browser");
        const notificationFields = fieldsToRender.filter(isNotificationField);
        const settingsAction = canOpenSettings ? (
          <Button
            aria-busy={settingsNavigation === "pending" ? true : undefined}
            disabled={settingsNavigation === "pending"}
            onClick={() => { void openSystemNotificationSettings(); }}
            variant="secondary"
            size="sm"
          >
            {t("settings.notificationCapability.openSettings")}
          </Button>
        ) : null;
        const settingsNote = settingsNavigation === "opened" || settingsNavigation === "unsupported" || settingsNavigation === "failed"
          ? <p role="status" className="perdura-text-secondary perdura-text-prose settings-inline-note">{t(settingsNavigation === "opened"
            ? "settings.notificationCapability.openSettingsOpened"
            : settingsNavigation === "failed"
              ? "settings.notificationCapability.openSettingsFailed"
              : "settings.notificationCapability.openSettingsUnsupported")}</p>
          : null;
        return (
          <SettingField
            anchorId={settingsFieldAnchorId("notifications.interaction_popup_enabled")}
            key="notifications"
            label={t("settings.notificationCapability.rowLabel")}
          >
            <span id={settingsFieldAnchorId("notifications.interaction_sound_enabled")} tabIndex={-1} />
            {popupCapability === "granted" ? <Row align="center" gap="normal" className="settings-notification-controls">
              {notificationFields.map((candidate) => <Inline as="label" align="center" gap="tight" className="perdura-text-metadata settings-notification-control" key={candidate.key}>
                <span>{candidate.title}</span>
                {fieldControl(candidate, controlKindFor(candidate) ?? "boolean", getByPath(draft, candidate.key))}
              </Inline>)}
              {soundError ? <span>{t("settings.notificationCapability.soundPreviewFailed")}</span> : null}
              {settingsAction}
            </Row> : <Row align="center" gap="normal" className="settings-notification-controls">
              <Button variant="secondary" disabled={popupBusy || popupCapability === null || settingsNavigation === "pending"} onClick={() => { void checkPopupPermission(canAuthorize); }}>
                {t(canAuthorize ? "settings.notificationCapability.authorize" : "settings.notificationCapability.recheck")}
              </Button>
              {settingsAction}
              {stillBlocked ? <span role="status" className="perdura-text-secondary perdura-text-prose settings-inline-note">{t("settings.notificationCapability.stillBlocked")}</span> : null}
            </Row>}
            {settingsNote}
            {needsRecovery || settingsNavigation === "unsupported" || settingsNavigation === "failed" ? <p role="status" className="perdura-text-secondary perdura-text-prose settings-inline-note">{t(popupCapability === "unavailable" && runtimeMode === "web-browser"
              ? "settings.notificationCapability.unavailable"
              : `settings.notificationCapability.recovery.${interactionPopupRecoveryGuide(runtimeMode)}`)}</p> : null}
          </SettingField>
        );
      }
      if (readOnly && field.secret) {
        const presentation = presentScopedValue({
          effectiveValue: field.effective_value,
          formatValue: secretStatus,
          inheritedFrom: field.inherited_from,
          localValue: field.local_value,
        });
        return (
          <SettingField
            anchorId={settingsFieldAnchorId(field.key)}
            help={field.description}
            key={field.key}
            label={field.title}
          >
            <span className="field field--readonly">
              {presentation.text}
            </span>
            {fieldRestartNote(field)}
          </SettingField>
        );
      }
      if (field.control_kind === "retry") {
        const retryControls = RETRY_CONTROLS.map(({ label, name }) => {
              const presentation = presentScopedValue({
                effectiveValue: numberIn(field.effective_value, name),
                inheritedFrom: field.inherited_from,
                localValue: numberIn(field.local_value, name),
              });
              const localValue = readOnly
                ? presentation.text
                : numberIn(getByPath(draft, field.key), name);
              return (
                <SettingField
                  anchorId={settingsFieldAnchorId(`${field.key}.${name}`)}
                  key={name}
                  label={t(label)}
                >
                  <FieldControl
                    ariaLabelledBy={settingsFieldAnchorId(`${field.key}.${name}`)}
                    editable={!readOnly && field.editable}
                    kind="number"
                    onChange={(next) => {
                      updateDraft(field.key, (current) => withRetryNumber(current, field, name, next));
                    }}
                    onCommit={bumpCommit}
                    placeholder={presentation.text}
                    value={localValue}
                  />
                </SettingField>
              );
            });
        if (groupTitle === undefined) {
          return (
            <SettingsGroup
              anchorId={settingsFieldAnchorId(field.key)}
              key={field.key}
              title={field.title}
            >
              {retryControls}
              {fieldRestartNote(field)}
            </SettingsGroup>
          );
        }
        return (
          <div
            id={settingsFieldAnchorId(field.key)}
            key={field.key}
            tabIndex={-1}
          >
            {retryControls}
            {fieldRestartNote(field)}
          </div>
        );
      }
      const controlKind = controlKindFor(field);
      if (controlKind === null) {
        return null;
      }
      // A summary reports what actually applies, so it reads the effective value; the
      // editor edits this scope's own value, so it reads the local one.
      const presentation = presentScopedFieldValue(field);
      const localValue = readOnly ? presentation.text : getByPath(draft, field.key);
      return (
        <SettingField
          anchorId={settingsFieldAnchorId(field.key)}
          dependent={field.depends_on != null && !compact}
          description={compact ? compactDescription(field) : undefined}
          help={compact || isNotificationField(field) ? undefined : field.description}
          key={field.key}
          label={field.title}
        >
          {fieldControl(field, controlKind, popupBlockedValue(field, localValue))}
          {field.key === "notifications.interaction_sound_enabled" && soundError ? (
            <span>
              {t("settings.notificationCapability.soundPreviewFailed")}
            </span>
          ) : null}
          {compact ? null : fieldRestartNote(field)}
        </SettingField>

      );
    });
  }

  function popupBlockedValue(field: LocalizedSettingsField, value: unknown): unknown {
    return field.key === "notifications.interaction_popup_enabled" && popupCapability !== "granted" && !readOnly ? false : value;
  }

  function compactDescription(field: LocalizedSettingsField): string | undefined {
    const firstRestart = visibleFields.find(requiresRestart);
    return firstRestart?.key === field.key ? t("settings.scopedSection.restartRequired") : undefined;
  }

  function fieldControl(field: LocalizedSettingsField, controlKind: PrimitiveControlKind, value: unknown) {
    const notificationField = isNotificationField(field);
    const presentation = presentScopedFieldValue(field);
    const popupField = field.key === "notifications.interaction_popup_enabled";
    const popupBlocked = popupField && popupCapability !== "granted";
    return (
      <FieldControl
        disabled={prerequisiteOff(field) || popupBlocked || (popupField && popupBusy)}
        ariaLabelledBy={notificationField ? undefined : settingsFieldAnchorId(field.key)}
        ariaDescribedBy={!notificationField && !compact && field.description ? `${settingsFieldAnchorId(field.key)}-description` : undefined}
        editable={!readOnly && field.editable}
        kind={controlKind}
        label={field.title}
        onChange={async (next) => {
          if (
            field.key === "notifications.interaction_popup_enabled" &&
            next === true &&
            getByPath(draft, field.key) !== true
          ) {
            const permission = await readInteractionPopupPermission(runtimeMode).catch((failure: unknown): PopupPermissionState => {
              pushFailureNotice(t("settings.notificationCapability.readFailed"), failure);
              return "unavailable";
            });
            setPopupCapability(permission);
            if (permission !== "granted") return;
          }
          if (
            field.key === "notifications.interaction_sound_enabled" &&
            next === true &&
            getByPath(draft, field.key) !== true
          ) {
            try {
              soundPreview.current ??= createInteractionSoundPort();
              await soundPreview.current.play();
              setSoundError(false);
            } catch (failure: unknown) {
              setSoundError(true);
              pushFailureNotice(
                t("settings.notificationCapability.soundPreviewFailed"),
                failure,
              );
              return;
            }
          }
          updateDraft(field.key, (current) => setByPath(current, field.key, next));
          if (controlKind !== "number") bumpCommit();
        }}
        onCommit={bumpCommit}
        placeholder={
          controlKind === "timezone"
            ? ownerScopeResetOptionLabel(field, target.scope)
            : presentation.inherited
              ? presentation.text
              : undefined
        }
        value={resolvedControlValue(field, value)}
      />
    );
  }

  const fields = (
    <Grid columns="implicit" gap="tight" className="settings-group-body">
      {leadingRow}
      {renderFieldNodes(visibleFields)}
      <SettingsDraftRecovery failure={saveFailure} onRetry={() => saveDraft(recovery?.retry ?? onSave)} onReload={async () => {
        try {
          const reloaded = recovery === null ? document : await recovery.reload();
          edits.current.clear();
          setDraft(buildScopedSettingsDraft(reloaded, fieldKeys));
          setSaveFailure(null);
        } catch (failure) { setSaveFailure(failure); }
      }} />
    </Grid>
  );
  // Each host draws one `SettingsSectionFrame` around the whole group list it
  // renders, so this section contributes a group and never a frame of its own.
  if (groupTitle !== undefined && collapsed) {
    return (
      <DisclosurePanel className="settings-disclosure" summary={<h2 id={anchorId} tabIndex={anchorId === undefined ? undefined : -1}>{groupTitle}</h2>} summaryClassName="settings-disclosure-head">
        {fields}
      </DisclosurePanel>
    );
  }
  return groupTitle === undefined ? (
    <Grid columns="implicit" className={compact ? "settings-flat-rows" : undefined}>{fields}</Grid>
  ) : (
    <SettingsGroup anchorId={anchorId} title={groupTitle} description={!compact && groupRequiresRestart ? <span role="note">{t("settings.scopedSection.restartRequired")}</span> : undefined}>
      {fields}
    </SettingsGroup>
  );
}
