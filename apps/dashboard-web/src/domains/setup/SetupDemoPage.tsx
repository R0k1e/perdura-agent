import { Grid } from "@/primitives/StyleUtilities";
import { useEffect, useRef, useState } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useClientConnectionState } from "@/app/clientConnectionState";
import { useAppServices } from "@/app/providers";
import { useWorkspaceNavigation } from "@/app/useWorkspaceNavigation";
import { useWorkspaceShellStore } from "@/app/workspaceShellStore";
import {
  connectFailureLine,
  connectedDraft,
  setupCompletionFailure,
  type ConnectFailure,
  subscriptionDraft,
  type ModelConnectFields,
} from "@/domains/modelRegistry/modelConnect";
import { ModelConnectForm } from "@/domains/modelRegistry/ModelConnectForm";
import type { ModelRegistryDraft } from "@/domains/modelRegistry/modelRegistryDraft";
import {
  draftFromModelEntry,
  modelSettingsPatchFromDrafts,
  providerDetailForName,
} from "@/domains/modelRegistry/modelRegistryMappers";
import {
  detectedSubscriptions,
  SubscriptionChoices,
  SubscriptionRecheck,
} from "@/domains/modelRegistry/SubscriptionImportRow";
import { useSubscriptionProbes } from "@/domains/modelRegistry/subscriptionImport";
import type { ModelSettingsViewOutput, ProviderDescriptor } from "@/generated/ui/schemas";
import { LOCALES, Locale } from "@/infra/i18n/locale";
import { useLocale } from "@/infra/i18n/LocaleProvider";
import { t } from "@/infra/i18n/t";
import { failureStatement } from "@/infra/platform/failurePresentation";
import { createMutationIntent } from "@/infra/platform/mutationIntent";
import { Button } from "@/primitives/Button";
import { LoadingIndicator } from "@/primitives/LoadingIndicator";
import { ProductBrand } from "@/primitives/ProductWordmark";
import { completeSetupMutationOptions } from "./setupMutationOptions";
import { useSetupConfigQuery, useSetupProviderOptionsCatalogQuery } from "./setupQueries";
import { useSetupStatusQuery } from "./setupStatusQuery";
import { readSetupProgress, writeSetupProgress, type SetupProgress } from "./setupProgress";

/** Where a failed connect belongs: under the button clicked, or on the form. */
type ConnectAttempt =
  | { kind: "subscription"; provider: string }
  | { kind: "form" };

function savedDrafts(models: ModelSettingsViewOutput | null | undefined): ModelRegistryDraft[] {
  return (models?.models ?? []).map((model, index) => draftFromModelEntry({
    id: `setup-model-${index}-${model.model_id}`,
    model: { ...model, reasoning_effort: model.reasoning_effort ?? null },
  }));
}

// Each language names itself, so a reader who cannot read the current one can
// still find theirs; the switch is small, so Chinese takes its short name.
const LANGUAGE_SWITCH_LABELS: Readonly<Record<Locale, string>> = {
  [Locale.EN]: "English",
  [Locale.ZH_CN]: "中文",
};

/**
 * The Dashboard language, offered before anything else on the first-run
 * screen. It is the same browser preference Settings shows, so a choice here
 * is kept there.
 */
function SetupLanguageSwitch({ locale, onChoose }: { locale: Locale; onChoose: (locale: Locale) => void }) {
  return (
    <div className="setup-language">
      <div className="setup-language-switch" role="group" aria-label={t("setup.firstRun.languageLabel")}>
        {LOCALES.map((option) => (
          <Button
            aria-pressed={option === locale}
            className="setup-language-option"
            key={option}
            lang={option}
            onClick={() => onChoose(option)}
            size="sm"
            variant="ghost"
          >
            {LANGUAGE_SWITCH_LABELS[option]}
          </Button>
        ))}
      </div>
    </div>
  );
}

/**
 * First run: the language switch, the wordmark, one line, one button per
 * detected subscription and a quiet way to use an API key. Every connect is one
 * completion request carrying the models: the server tests the default once,
 * saves it only if that passes and completes, so a failure leaves the
 * configuration as it was and the person on this screen.
 */
export function SetupDemoPage() {
  // Setup reads the language itself, so a choice on its switch re-renders all of it at once.
  const { locale, setLocale } = useLocale();
  const { api } = useAppServices();
  const { activeConnection } = useClientConnectionState();
  const shell = useWorkspaceShellStore();
  const { openCenter } = useWorkspaceNavigation();
  const queryClient = useQueryClient();
  const connectionId = activeConnection?.id ?? "inactive";
  const optionsCatalogQuery = useSetupProviderOptionsCatalogQuery(connectionId);
  const configQuery = useSetupConfigQuery();
  const setupStatusQuery = useSetupStatusQuery({ enabled: true });
  const completeSetup = useMutation(completeSetupMutationOptions({ api, queryClient, connectionId }));
  const providerDetails: readonly ProviderDescriptor[] = optionsCatalogQuery.data?.protocol_details ?? [];
  const setupLocked = setupStatusQuery.data !== undefined && setupStatusQuery.data.phase !== "complete";
  const [progress, setProgress] = useState<SetupProgress>(readSetupProgress);
  const apiKeyScreen = progress.apiKeyScreen;
  const setApiKeyScreen = (open: boolean) => setProgress((current) => ({ apiKeyScreen: open, provider: open ? null : current.provider, model: open ? null : current.model }));
  useEffect(() => writeSetupProgress(progress), [progress]);
  const [checkAsked, setCheckAsked] = useState(false);
  const [attempt, setAttempt] = useState<ConnectAttempt | null>(null);
  const [failure, setFailure] = useState<Readonly<{ attempt: ConnectAttempt; failure: ConnectFailure }> | null>(null);
  const [savedDefaultCheck, setSavedDefaultCheck] = useState<{
    connectionId: string;
    verifying: boolean;
    failure: string | null;
  } | null>(null);
  const currentDefaultCheck = savedDefaultCheck?.connectionId === connectionId ? savedDefaultCheck : null;
  const attemptedSavedDefault = useRef<string | null>(null);
  const { probes, recheck, refreshing, refreshFailure } = useSubscriptionProbes(api, providerDetails, async () => {
    const result = await optionsCatalogQuery.refetch({ throwOnError: true });
    if (result.error !== null) throw result.error;
  });

  useEffect(() => {
    if (!setupLocked) return undefined;
    const handleBeforeUnload = (event: BeforeUnloadEvent) => {
      event.preventDefault();
      event.returnValue = "";
    };
    window.addEventListener("beforeunload", handleBeforeUnload);
    return () => window.removeEventListener("beforeunload", handleBeforeUnload);
  }, [setupLocked]);

  function finishSetup(): void {
    writeSetupProgress({ apiKeyScreen: false, provider: null, model: null });
    shell.setSetupOverlayOpen(false);
    openCenter("home");
  }

  async function completeOverSavedConfiguration(): Promise<string | null> {
    const completion = await completeSetup.mutateAsync(createMutationIntent({}));
    if (!completion.completed) {
      const refused = setupCompletionFailure(completion);
      return refused.action === null ? refused.line : `${refused.line} ${refused.action}`;
    }
    finishSetup();
    return null;
  }

  // A default model saved outside this page, by `perdura provider set`, is the
  // same canonical configuration this page saves. One completion attempt on
  // entry gives it the same answer: the server's inference check decides, and a
  // failure stays here with its reason.
  const configData = configQuery.data;
  const savedDefaultModelId = configData?.models?.default_model_id?.trim() ?? "";
  useEffect(() => {
    if (!setupLocked || savedDefaultModelId === "" || currentDefaultCheck !== null || attemptedSavedDefault.current === connectionId) return;
    attemptedSavedDefault.current = connectionId;
    setSavedDefaultCheck({ connectionId, verifying: true, failure: null });
    const reportFailure = (failure: string) => setSavedDefaultCheck({ connectionId, verifying: false, failure });
    void completeOverSavedConfiguration()
      .then((refusal) => { if (refusal !== null) reportFailure(refusal); })
      .catch((error: unknown) => reportFailure(failureStatement(error)));
  });

  async function connect(nextAttempt: ConnectAttempt, buildDraft: (saved: readonly ModelRegistryDraft[]) => ModelRegistryDraft): Promise<void> {
    setAttempt(nextAttempt);
    setFailure(null);
    setSavedDefaultCheck({ connectionId, verifying: false, failure: null });
    const fail = (failed: ConnectFailure) => setFailure({ attempt: nextAttempt, failure: failed });
    const failLine = (line: string) => fail(connectFailureLine(line));
    try {
      const saved = savedDrafts(configData?.models);
      const draft = buildDraft(saved);
      const models = saved.some((model) => model.model_id === draft.model_id) ? saved : [...saved, draft];
      // One request: the server tests the default once, saves only if it passes, then completes.
      const completion = await completeSetup.mutateAsync(createMutationIntent({ models: modelSettingsPatchFromDrafts(draft.model_id, models, providerDetails) }));
      if (!completion.completed) {
        fail(setupCompletionFailure(completion));
        return;
      }
      finishSetup();
    } catch (error) {
      failLine(failureStatement(error));
    } finally {
      setAttempt(null);
    }
  }

  function connectSubscription(providerName: string, modelName: string): void {
    const provider = providerDetailForName(providerDetails, providerName);
    if (provider === null || !(probes[providerName]?.models ?? []).includes(modelName)) return;
    void connect({ kind: "subscription", provider: providerName }, (saved) =>
      // Retrying a subscription already saved uses its entry rather than adding another.
      saved.find((model) => model.protocol === providerName && model.model_name === modelName)
        ?? subscriptionDraft({ idPrefix: "setup-model", modelName, provider, existing: saved, providerDetails }));
  }

  function connectWithKey(fields: ModelConnectFields): void {
    void connect({ kind: "form" }, (saved) => connectedDraft({ idPrefix: "setup-model", fields, existing: saved, providerDetails }));
  }

  if (configQuery.isError && configData === undefined) {
    return (
      <Grid columns="implicit" className="runtime-boot-screen">
        <Grid columns="implicit" gap="tight" className="pane-frame pane-body runtime-boot-card">
          <p role="alert">{failureStatement(configQuery.error)}</p>
          <Button variant="primary" onClick={() => { void configQuery.refetch(); }}>{t("plugins.catalog.retry")}</Button>
        </Grid>
      </Grid>
    );
  }

  const verifyingSavedDefault = currentDefaultCheck?.verifying ?? (setupLocked && savedDefaultModelId !== "");
  if (setupStatusQuery.data === undefined || configData === undefined || verifyingSavedDefault) {
    return (
      <Grid columns="implicit" className="runtime-boot-screen">
        <LoadingIndicator showLabel label={t(verifyingSavedDefault ? "setup.setupDemoPage.verifyingSavedDefault" : "setup.setupDemoPage.statusChecking")} />
      </Grid>
    );
  }

  const savedDefaultFailure = currentDefaultCheck?.failure ?? null;
  const subscriptions = detectedSubscriptions(providerDetails, probes);
  const probing = optionsCatalogQuery.isPending || (subscriptions.length === 0 && Object.values(probes).some((probe) => probe.status === "checking"));
  const showsForm = apiKeyScreen || (subscriptions.length === 0 && !probing);
  const keyProviders = providerDetails.filter((detail) => detail.requires_api_key);
  const formFailure = failure?.attempt.kind === "form" ? failure.failure : null;
  const subscriptionFailure = failure?.attempt.kind === "subscription" ? { provider: failure.attempt.provider, ...failure.failure } : null;
  const importingProvider = attempt?.kind === "subscription" ? attempt.provider : attempt?.kind === "form" ? "" : null;

  return (
    <Grid as="main" columns="implicit" className="setup-first-run">
      <Grid columns="single" gap="0" className="setup-first-run-box">
        <SetupLanguageSwitch locale={locale} onChoose={setLocale} />
        <ProductBrand className="setup-wordmark" />
        <p className="setup-first-run-lead">{t(showsForm ? "setup.firstRun.connectLead" : "app.headline")}</p>
        {savedDefaultFailure === null ? null : <p className="model-connect-failure" role="alert">{savedDefaultFailure}</p>}
        {optionsCatalogQuery.isError ? <p className="model-connect-failure" role="alert">{failureStatement(optionsCatalogQuery.error)}</p> : null}
        {probing && !showsForm && !optionsCatalogQuery.isError ? <LoadingIndicator label={t("modelRegistry.subscriptionImport.searching")} size="sm" /> : null}
        {showsForm ? (
          <>
            <ModelConnectForm
              connecting={attempt?.kind === "form"}
              failure={formFailure}
              key={keyProviders.map((detail) => detail.name).join("\n")}
              onConnect={connectWithKey}
              providers={keyProviders}
              submitClassName="setup-first-run-button"
            />
            {subscriptions.length > 0
              ? <Button className="setup-first-run-quiet" disabled={attempt !== null} onClick={() => { setApiKeyScreen(false); setFailure(null); }} variant="ghost">{t("setup.firstRun.back")}</Button>
              : <SubscriptionRecheck asked={checkAsked} onRecheck={() => { setCheckAsked(true); recheck(); }} probes={probes} providerDetails={providerDetails} refreshFailure={refreshFailure} refreshing={refreshing} />}
          </>
        ) : subscriptions.length > 0 ? (
          <>
            <SubscriptionChoices
              failure={subscriptionFailure}
              footer={<Button className="setup-first-run-quiet" disabled={attempt !== null} onClick={() => { setApiKeyScreen(true); setFailure(null); }} variant="ghost">{t("setup.firstRun.useApiKey")}</Button>}
              importingProvider={importingProvider}
              onImport={connectSubscription}
              onStep={(step) => setProgress({ apiKeyScreen: false, ...step })}
              step={{ provider: progress.provider, model: progress.model }}
              probes={probes}
              providerDetails={providerDetails}
            />
          </>
        ) : null}
      </Grid>
    </Grid>
  );
}
