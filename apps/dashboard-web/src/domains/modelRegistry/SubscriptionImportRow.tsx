import { Cluster, Grid } from "@/primitives/StyleUtilities";
import { useState, type ReactNode } from "react";
import { ArrowClockwise } from "@phosphor-icons/react";
import type { ProviderDescriptor } from "@/generated/ui/schemas";
import { t } from "@/infra/i18n/t";
import { FailureNote } from "@/infra/platform/failurePresentation";
import { ConnectFailureBlock } from "./ConnectFailureBlock";
import type { ConnectFailure } from "./modelConnect";
import { Button } from "@/primitives/Button";
import { LoadingIndicator } from "@/primitives/LoadingIndicator";
import { Combobox } from "@/primitives/Combobox";
import {
  localSubscriptionProviders,
  subscriptionLabel,
  type SubscriptionProbes,
} from "./subscriptionImport";
import { hint } from "@/primitives/tooltip";

const NO_PROVIDERS: ReadonlySet<string> = new Set();

type ImportProps = {
  importingProvider: string | null;
  onImport: (provider: string) => void;
  probes: SubscriptionProbes;
  providerDetails: readonly ProviderDescriptor[];
};

/** Subscriptions whose probe found a usable login on this host, in catalog order. */
export function detectedSubscriptions(
  providerDetails: readonly ProviderDescriptor[],
  probes: SubscriptionProbes,
): readonly ProviderDescriptor[] {
  return localSubscriptionProviders(providerDetails).filter((detail) => probes[detail.name]?.status === "available");
}

function unavailableReason(errorCode: string | null): string {
  if (errorCode === "authentication_failed") return t("modelRegistry.subscriptionImport.unavailableReason.authentication_failed");
  if (errorCode === "timeout" || errorCode === "transport_failed") return t("modelRegistry.subscriptionImport.unavailableReason.network");
  return t("modelRegistry.subscriptionImport.unavailableReason.other");
}

/** The reason a login is unavailable, in the page's language; the backend's own sentence is never part of it. */
function ProbeFailure({ detail, labelled = true, probes }: { detail: ProviderDescriptor; labelled?: boolean; probes: SubscriptionProbes }) {
  const probe = probes[detail.name];
  const label = subscriptionLabel(detail);
  if (probe === undefined || probe.message === null) return <FailureNote context={label} failure={probe?.failure} />;
  const reason = unavailableReason(probe.errorCode ?? null);
  return <span>{labelled ? `${label}: ${reason}` : reason}</span>;
}

/**
 * First run's offer: one large button per detected subscription, all alike,
 * because detection order is not a recommendation. Choosing one opens its model
 * picker in place, and only Start enters. The picker starts on the first model
 * in the order its provider returns, so Start is ready at once.
 */
export function SubscriptionChoices({ failure, footer = null, importingProvider, onImport, onStep, probes, providerDetails, step }: Omit<ImportProps, "onImport"> & {
  /** The picker a reload resumes at, and the callback that reports each change of it. */
  step?: Readonly<{ provider: string | null; model: string | null }>;
  onStep?: (step: Readonly<{ provider: string | null; model: string | null }>) => void;
  failure: (ConnectFailure & Readonly<{ provider: string }>) | null;
  /** What follows the choices, such as another way in; an open picker replaces it with its own way back. */
  footer?: ReactNode;
  onImport: (provider: string, modelName: string) => void;
}) {
  const [picking, setPickingState] = useState<string | null>(step?.provider ?? null);
  const [chosen, setChosenState] = useState<string | null>(step?.model ?? null);
  const move = (provider: string | null, model: string | null) => { setPickingState(provider); setChosenState(model); onStep?.({ provider, model }); };
  const subscriptions = detectedSubscriptions(providerDetails, probes);
  const picked = subscriptions.find((detail) => detail.name === picking);
  if (picked !== undefined) {
    const label = subscriptionLabel(picked);
    const busy = importingProvider !== null;
    const models = probes[picked.name]?.models ?? [];
    const selected = chosen !== null && models.includes(chosen) ? chosen : models[0] ?? null;
    return <Grid columns="single" className="setup-first-run-choices" aria-label={t("modelRegistry.subscriptionImport.ariaLabel")}>
      <Grid columns="single" gap="normal" className="setup-first-run-pick">
        <strong>{label}</strong>
        <Grid columns="single" gap="tight" className="perdura-text-metadata setup-first-run-pick-field">
          <span aria-hidden="true">{t("modelRegistry.connect.modelLabel")}</span>
          <Combobox
            allowCustom={false}
            ariaLabel={t("modelRegistry.connect.modelLabel")}
            disabled={busy}
            emptyMessage={t("modelRegistry.subscriptionImport.noModelsAvailable", { provider: label })}
            loadingMessage={t("modelRegistry.editor.modelNameLoading")}
            onChange={(model) => move(picking, model)}
            options={models.map((model) => ({ value: model }))}
            placeholder={t("modelRegistry.subscriptionImport.chooseModel")}
            toggleLabel={t("modelRegistry.editor.modelNameToggle")}
            useCustomLabel={(value) => t("modelRegistry.editor.modelNameUseCustom", { value })}
            value={selected ?? ""}
          />
        </Grid>
        <Button
          className="setup-first-run-button"
          disabled={busy || selected === null}
          onClick={() => { if (selected !== null) onImport(picked.name, selected); }}
          variant="primary"
        >
          {importingProvider === picked.name
            ? <LoadingIndicator label={t("modelRegistry.connect.connecting")} size="sm" />
            : t("modelRegistry.subscriptionImport.start")}
        </Button>
        {failure?.provider === picked.name ? <ConnectFailureBlock failure={failure} /> : null}
      </Grid>
      <Button className="setup-first-run-quiet" disabled={busy} onClick={() => { move(null, null); }} variant="ghost">{t("modelRegistry.subscriptionImport.chooseAnother")}</Button>
    </Grid>;
  }
  return <Grid columns="single" className="setup-first-run-choices" aria-label={t("modelRegistry.subscriptionImport.ariaLabel")}>
    {subscriptions.map((detail) => (
      <Grid columns="single" gap="tight" className="setup-first-run-choice" key={detail.name}>
        <Button
          className="setup-first-run-button"
          disabled={importingProvider !== null}
          onClick={() => { move(detail.name, null); }}
          variant="secondary"
        >
          {t("modelRegistry.subscriptionImport.continueWith", { label: subscriptionLabel(detail) })}
        </Button>
      </Grid>
    ))}
    {footer}
  </Grid>;
}

/** Why a login the catalog expected was not usable, and the way to look again. */
export function SubscriptionRecheck({ asked, onRecheck, probes, providerDetails, refreshFailure, refreshing }: {
  /** Whether the person asked to check; what was found is stated only then, and the control itself stays quiet. */
  asked: boolean;
  onRecheck: () => void;
  probes: SubscriptionProbes;
  providerDetails: readonly ProviderDescriptor[];
  refreshFailure: unknown;
  refreshing: boolean;
}) {
  const expected = localSubscriptionProviders(providerDetails).filter(
    (detail) => {
      const probe = probes[detail.name];
      // A login that simply is not set up here is the ordinary answer, not a problem to report.
      return probe?.status === "unavailable" && probe.errorCode !== "invalid_configuration" && (detail.login_status === "logged_in" || detail.login_status === "unknown");
    },
  );
  const stated = asked && !refreshing;
  return <Grid columns="single" gap="tight" className="setup-first-run-recheck">
    {stated ? expected.map((detail) => <p className="status-note" key={detail.name}><ProbeFailure detail={detail} probes={probes} /></p>) : null}
    {stated ? <FailureNote failure={refreshFailure} /> : null}
    <Button disabled={refreshing} onClick={onRecheck} size="sm" variant="ghost">
      {refreshing ? <LoadingIndicator label={t("modelRegistry.subscriptionImport.searching")} size="sm" /> : t("modelRegistry.subscriptionImport.recheckSubscriptions")}
    </Button>
  </Grid>;
}

/**
 * The Models page's offer: subscriptions on this host with no connected model
 * yet. A probe reads the default local login, so its failure says nothing about
 * a model holding its own auth file.
 */
export function LocalSubscriptionList({
  catalogPending,
  connectedProviders = NO_PROVIDERS,
  importingProvider,
  onImport,
  onRecheck,
  probes,
  providerDetails,
  providersWithOwnAuthFile = NO_PROVIDERS,
  refreshFailure,
  refreshing,
}: ImportProps & {
  catalogPending: boolean;
  connectedProviders?: ReadonlySet<string>;
  onRecheck: () => void;
  providersWithOwnAuthFile?: ReadonlySet<string>;
  refreshFailure: unknown;
  refreshing: boolean;
}) {
  const subscriptions = localSubscriptionProviders(providerDetails).filter(
    (detail) => !connectedProviders.has(detail.name)
      && (detail.login_status === "logged_in" || detail.login_status === "unknown" || probes[detail.name] !== undefined)
      && !(providersWithOwnAuthFile.has(detail.name) && probes[detail.name]?.status === "unavailable")
      && probes[detail.name]?.errorCode !== "invalid_configuration",
  );
  return <Grid columns="implicit" gap="tight" className="settings-model-local" aria-label={t("modelRegistry.subscriptionImport.ariaLabel")}>
    <Cluster wrap="nowrap" justify="space-between" gap="0" className="perdura-text-metadata perdura-text-semibold settings-model-list-heading">
      <span>{t("modelRegistry.subscriptionImport.heading")}</span>
      <Button
        aria-label={t("modelRegistry.subscriptionImport.recheck")}
        disabled={catalogPending || refreshing}
        onClick={onRecheck}
        {...hint(t("modelRegistry.subscriptionImport.recheck"))}
        variant="icon"
      >
        <ArrowClockwise aria-hidden="true" size={14} />
      </Button>
    </Cluster>
    {catalogPending ? <LoadingIndicator label={t("modelRegistry.subscriptionImport.searching")} size="sm" /> : null}
    {!catalogPending && subscriptions.length === 0 ? <p className="status-note">{t("modelRegistry.subscriptionImport.noneFound")}</p> : null}
    {subscriptions.map((detail) => {
      const probe = probes[detail.name];
      return <Cluster wrap="nowrap" justify="space-between" gap="normal" className="settings-model-local-row" key={detail.name}>
        <Grid columns="single" gap="0" className="settings-model-local-copy">
          <strong>{subscriptionLabel(detail)}</strong>
          {probe?.status === "available" ? <small>{t("modelRegistry.subscriptionImport.signedInHere")}</small>
            : probe?.status === "unavailable" ? <small><ProbeFailure detail={detail} labelled={false} probes={probes} /></small>
            : probe?.status === "checking" ? <LoadingIndicator label={t("modelRegistry.subscriptionImport.searching")} size="sm" />
            : <small>{t("modelRegistry.subscriptionImport.notChecked")}</small>}
        </Grid>
        {probe?.status === "available" ? <Button disabled={importingProvider !== null} onClick={() => onImport(detail.name)} size="sm" variant="secondary">
          {importingProvider === detail.name ? t("modelRegistry.connect.connecting") : t("modelRegistry.connect.connect")}
        </Button> : null}
      </Cluster>;
    })}
    <FailureNote failure={refreshFailure} />
  </Grid>;
}
