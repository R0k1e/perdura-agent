import { Grid } from "@/primitives/StyleUtilities";
import type { ReactNode } from "react";
import type {
  DashboardSettingsGroupKind,
  ScopedSettingsPatch,
} from "@/generated/ui/schemas";
import type {
  LocalizedSettingsDocument,
  LocalizedSettingsGroup,
  LocalizedSettingsSurface,
} from "./settingsPresentation";
import type { ScopedSettingsTarget } from "./scopedSettingsTarget";
import { LoadingIndicator } from "@/primitives/LoadingIndicator";
import { Select } from "@/primitives/Select";
import type { SelectOption } from "@/primitives/Select";
import { SettingsGroup, SettingsRow, SettingsSectionFrame } from "@/primitives/settingsDisplay";
import { t } from "@/infra/i18n/t";
import { Locale, useLocale } from "@/infra/i18n";
import { languageName } from "@/infra/i18n/languageName";
import { LOCALES } from "@/infra/i18n/locale";
import { ProductUpdatesGroup, type BackendSectionQuery } from "./BackendSection";
import { ScopedSettingsSection } from "./ScopedSettingsSection";
import { SystemSetupGroup } from "./SystemSection";
import { settingsGroupAnchorId } from "./settingsSearch";

// The catalog group that carries the operator's presentation settings: the
// timezone their timestamps are rendered in and the language the Agent
// addresses them in.
const PROFILE_GROUP_ID = "profile";

type GeneralGroupRendererProps = {
  backendSectionQuery: BackendSectionQuery;
  document: LocalizedSettingsDocument | null;
  group: LocalizedSettingsGroup;
  onSave: (patch: ScopedSettingsPatch) => Promise<void>;
  scopedSettingsFailed: boolean;
  scopedSettingsLoading: boolean;
  target: ScopedSettingsTarget;
};

type GeneralGroupRenderer = (props: GeneralGroupRendererProps) => ReactNode;

const GENERAL_GROUP_RENDERERS: Record<DashboardSettingsGroupKind, GeneralGroupRenderer> = {
  "scoped-fields": renderScopedFieldsGroup,
  connections: renderInvalidGeneralGroup,
  "product-updates": renderProductUpdatesGroup,
  "system-paths": renderInvalidGeneralGroup,
  "setup-entry": renderSetupGroup,
  "default-model": renderInvalidGeneralGroup,
  "model-registry": renderInvalidGeneralGroup,
  "add-secret": renderInvalidGeneralGroup,
  "stored-secrets": renderInvalidGeneralGroup,
};

export function GeneralSettingsSection({
  backendSectionQuery,
  document,
  onSave,
  scopedSettingsFailed,
  scopedSettingsLoading,
  surface,
  target,
}: {
  backendSectionQuery: BackendSectionQuery;
  document: LocalizedSettingsDocument | null;
  onSave: (patch: ScopedSettingsPatch) => Promise<void>;
  scopedSettingsFailed: boolean;
  scopedSettingsLoading: boolean;
  surface: LocalizedSettingsSurface;
  target: ScopedSettingsTarget;
}) {
  return (
    <SettingsSectionFrame>
      <Grid columns="implicit" className="settings-flat-rows">
      {surface.groups.map((group) => {
        const Renderer = GENERAL_GROUP_RENDERERS[group.kind];
        return (
          <Renderer
            backendSectionQuery={backendSectionQuery}
            document={document}
            group={group}
            key={group.id}
            onSave={onSave}
            scopedSettingsFailed={scopedSettingsFailed}
            scopedSettingsLoading={scopedSettingsLoading}
            target={target}
          />
        );
      })}
      </Grid>
    </SettingsSectionFrame>
  );
}

/**
 * The Dashboard's own display language. It is a preference of this browser, not
 * a setting of any scope, so it is not a catalog field — but it answers the same
 * question as the two fields beside it, and a reader looking for "what language
 * is this in" reads one group rather than two.
 */
function DisplayLanguageRow() {
  const { locale, setLocale } = useLocale();
  const options: readonly SelectOption<Locale>[] = LOCALES.map((option) => ({
    label: languageName(option),
    value: option,
  }));
  return (
    <SettingsRow className="setting-row setting-row--field" label={t("settings.language.rowLabel")}>
      <Select
        // LOCALES is a fixed, always non-empty constant and `locale` always
        // resolves to one of its members, so neither string below can ever
        // reach the screen; they satisfy the required props for that
        // unreachable branch rather than describing a real empty/unset state.
        ariaLabel={t("settings.language.selectAriaLabel")}
        emptyOptionsMessage={t("settings.language.selectAriaLabel")}
        onChange={setLocale}
        options={options}
        placeholder={t("settings.language.rowLabel")}
        value={locale}
      />
    </SettingsRow>
  );
}

function renderScopedFieldsGroup(props: GeneralGroupRendererProps) {
  if (props.document === null) {
    return renderScopedAvailability(props);
  }
  return (
    <div id={settingsGroupAnchorId(props.group.id)} tabIndex={-1}><ScopedSettingsSection
      compact
      document={props.document}
      fieldKeys={props.group.field_keys ?? []}
      leadingRow={
        props.group.id === PROFILE_GROUP_ID ? <DisplayLanguageRow /> : null
      }
      onSave={props.onSave}
      // Every group kind this section renders is built only for the Instance settings
      // catalog, and no job archives the instance. The read-only surfaces are the
      // owner-scoped ones, which never route here.
      readOnly={false}
      saveLabel={props.group.title}
      target={props.target}
    /></div>
  );
}

function renderProductUpdatesGroup({ group }: GeneralGroupRendererProps) {
  return (
    <ProductUpdatesGroup
      anchorId={settingsGroupAnchorId(group.id)}
      title={group.title}
    />
  );
}

function renderSetupGroup({ group }: GeneralGroupRendererProps) {
  return (
    <SystemSetupGroup
      anchorId={settingsGroupAnchorId(group.id)}
      title={group.title}
    />
  );
}

function renderScopedAvailability({
  group,
  scopedSettingsFailed,
  scopedSettingsLoading,
}: GeneralGroupRendererProps) {
  return (
    <SettingsGroup
      anchorId={settingsGroupAnchorId(group.id)}
      title={group.title}
    >
      {scopedSettingsLoading ? (
        <LoadingIndicator label={t("settings.routeView.loadingSettings")} />
      ) : null}
      {scopedSettingsFailed ? (
        <p className="status-error">{t("settings.routeView.settingsLoadError")}</p>
      ) : null}
      {!scopedSettingsLoading && !scopedSettingsFailed ? (
        <p className="status-note">{t("settings.routeView.settingsUnavailable")}</p>
      ) : null}
    </SettingsGroup>
  );
}

function renderInvalidGeneralGroup({ group }: GeneralGroupRendererProps) {
  return (
    <SettingsGroup
      anchorId={settingsGroupAnchorId(group.id)}
      title={group.title}
    >
      <p className="status-error">
        {t("settings.routeView.invalidCatalogGroup", {
          kind: group.kind,
          surface: "General",
        })}
      </p>
    </SettingsGroup>
  );
}
