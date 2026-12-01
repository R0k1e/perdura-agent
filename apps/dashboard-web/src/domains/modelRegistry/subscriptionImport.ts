import { useCallback, useEffect, useRef, useState } from "react";
import { readRuntimeProviderModelsEndpointUiApiV1RuntimeProviderModelsGet } from "@/generated/ui/client";
import type { ProviderDescriptor, ProviderErrorCodeOutput } from "@/generated/ui/schemas";
import type { ApiClient } from "@/infra/platform/apiClient";
import { t } from "@/infra/i18n/t";
import type { SelectOption } from "@/primitives/Select";

/**
 * Discovering a local subscription and turning it into a registry entry, for
 * every surface that offers it. Setup owned this privately, which is why the
 * Models settings page — the other place an operator adds a model — could not
 * offer it at all.
 *
 * A provider that answered and reported no usable model is a different fact
 * from a probe whose request never landed, so the two never share a slot.
 */
export type SubscriptionProbeState = Readonly<{
  message: string | null;
  errorCode: ProviderErrorCodeOutput | null;
  failure: unknown;
  // The models the provider listed, in its order. Order says nothing about which
  // to use, so no surface preselects one from it.
  models: readonly string[];
  status: "available" | "checking" | "unavailable";
}>;

export type SubscriptionProbes = Readonly<Record<string, SubscriptionProbeState>>;

/** Providers that hold a local credential rather than asking for an API key. */
export function localSubscriptionProviders(
  providerDetails: readonly ProviderDescriptor[],
): readonly ProviderDescriptor[] {
  return providerDetails.filter((detail) => !detail.requires_api_key);
}

/**
 * Providers a saved model authenticates through its own auth file. A probe reads
 * the default local login, so its failure says nothing about those models.
 */
export function providersWithOwnAuthFile(
  models: readonly Readonly<{ protocol: string; auth_file: string }>[],
): ReadonlySet<string> {
  return new Set(
    models.filter((model) => model.auth_file.trim() !== "").map((model) => model.protocol),
  );
}

async function probeSubscriptionProvider(
  api: ApiClient,
  providerDetail: ProviderDescriptor,
): Promise<SubscriptionProbeState> {
  try {
    const models = await readRuntimeProviderModelsEndpointUiApiV1RuntimeProviderModelsGet(
      { provider: providerDetail.name },
      undefined,
      api.fetch,
    );
    const modelNames = models.models.map((model) => model.model_name).filter((name) => name !== "");
    if (modelNames.length > 0) {
      return {
        message: null,
        errorCode: null,
        failure: null,
        models: modelNames,
        status: "available",
      };
    }
    // The provider's own reason is the operator's only clue why discovery
    // failed; it is never replaced with generic copy.
    return {
      message:
        models.error
        ?? t("modelRegistry.subscriptionImport.noModelsAvailable", {
          provider: providerDetail.name,
        }),
      errorCode: models.error_code ?? null,
      failure: null,
      models: [],
      status: "unavailable",
    };
  } catch (error) {
    return {
      message: null,
      errorCode: null,
      failure: error,
      models: [],
      status: "unavailable",
    };
  }
}

/**
 * Probe local subscriptions on entry and on explicit recheck; catalog reads
 * remain declarations rather than evidence of a usable login.
 */
export function useSubscriptionProbes(
  api: ApiClient,
  providerDetails: readonly ProviderDescriptor[],
  refreshDescriptors: () => Promise<void>,
): Readonly<{
  probes: SubscriptionProbes;
  recheck: () => void;
  refreshing: boolean;
  refreshFailure: unknown;
}> {
  const [probes, setProbes] = useState<SubscriptionProbes>({});
  const [refreshing, setRefreshing] = useState(false);
  const [refreshFailure, setRefreshFailure] = useState<unknown>(null);
  const refreshRef = useRef(refreshDescriptors);
  useEffect(() => {
    refreshRef.current = refreshDescriptors;
  }, [refreshDescriptors]);
  const apiRef = useRef(api);
  const detailsRef = useRef(providerDetails);
  const generationRef = useRef(0);
  const apiRoot = api.rootUrl();
  useEffect(() => {
    apiRef.current = api;
  }, [api]);
  useEffect(() => {
    detailsRef.current = providerDetails;
  }, [providerDetails]);

  useEffect(() => {
    setProbes({});
    setRefreshing(false);
    setRefreshFailure(null);
    return () => {
      generationRef.current += 1;
    };
  }, [apiRoot]);

  const recheck = useCallback(() => {
    const selectedApi = apiRef.current;
    const selectedRoot = selectedApi.rootUrl();
    const candidates = localSubscriptionProviders(detailsRef.current);
    const generation = ++generationRef.current;
    const isCurrent = () => generation === generationRef.current
      && selectedRoot === apiRef.current.rootUrl();
    setRefreshing(true);
    setRefreshFailure(null);
    setProbes(Object.fromEntries(candidates.map((detail) => [detail.name, {
        message: null, errorCode: null, failure: null, models: [],
        status: "checking" as const,
    }])));
    void refreshRef.current().then(async () => {
      if (!isCurrent()) return;
      await Promise.all(candidates.map(async (detail) => {
        const result = await probeSubscriptionProvider(selectedApi, detail);
        if (isCurrent()) setProbes((current) => ({ ...current, [detail.name]: result }));
      }));
    }).catch((error: unknown) => {
      if (isCurrent()) {
        setRefreshFailure(error);
        setProbes(Object.fromEntries(candidates.map((detail) => [detail.name, {
          message: null, errorCode: null, failure: error, models: [],
          status: "unavailable" as const,
        }])));
      }
    }).finally(() => {
      if (isCurrent()) setRefreshing(false);
    });
  }, []);
  const candidatesKey = localSubscriptionProviders(providerDetails).map((provider) => provider.name).sort().join("\n");
  useEffect(() => {
    if (candidatesKey) recheck();
  }, [apiRoot, candidatesKey, recheck]);
  return { probes, recheck, refreshing, refreshFailure };
}

/**
 * The model ID a model name suggests: its last path segment as a lowercase
 * slug of letters, digits and single hyphens, so `anthropic/claude-sonnet-4.5`
 * reads `claude-sonnet-4-5`. The Host names a model's key secret from the ID's
 * ASCII letters and digits, so such a slug always binds one. Blank when the
 * name holds no ASCII letter or digit.
 */
export function modelIdFromModelName(modelName: string): string {
  const slugs = modelName.split("/").map((segment) => segment.toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-+|-+$/g, ""));
  return slugs.filter((slug) => slug !== "").pop() ?? "";
}

/**
 * A registry id for one discovered model that no existing entry already holds.
 * Two subscriptions can offer the same model name, and an id collision would
 * silently replace one entry with the other. The first repeat reads `-2`.
 */
export function uniqueModelId(
  baseModelId: string,
  existingIds: readonly string[],
): string {
  const base = baseModelId.trim() || "model";
  const taken = new Set(existingIds.map((id) => id.trim()));
  if (!taken.has(base)) {
    return base;
  }
  let suffix = 2;
  while (taken.has(`${base}-${suffix}`)) {
    suffix += 1;
  }
  return `${base}-${suffix}`;
}

/**
 * Subscriptions an operator knows by product name rather than by provider id.
 * Any other provider is offered under the label it declares.
 */
function knownSubscriptionName(provider: string): string | undefined {
  const known: Readonly<Record<string, string>> = {
    "claude-code": t("modelRegistry.subscriptionImport.claudeCodeLabel"),
    "openai-codex": t("modelRegistry.subscriptionImport.codexLabel"),
  };
  return known[provider];
}

export function subscriptionLabel(detail: Pick<ProviderDescriptor, "name" | "auth_label">): string {
  return knownSubscriptionName(detail.name) ?? (detail.auth_label || detail.name);
}

/**
 * API-key providers by the official name of the API each speaks. These are
 * product names, the same in every language, so they are not catalog copy.
 */
const API_PROVIDER_NAMES: Readonly<Record<string, string>> = {
  anthropic: "Anthropic Messages",
  openai: "OpenAI Chat Completions",
  responses: "OpenAI Responses",
};

/**
 * The provider list: API styles, then subscriptions. When both are offered each
 * sits under its own heading, so a subscription never reads as an API style.
 */
export function providerSelectOptions(providers: readonly ProviderDescriptor[]): readonly SelectOption<string>[] {
  const apiKey = providers.filter((detail) => detail.requires_api_key);
  const subscriptions = localSubscriptionProviders(providers);
  const grouped = apiKey.length > 0 && subscriptions.length > 0;
  const option = (group: string) => (detail: ProviderDescriptor): SelectOption<string> => ({
    label: providerDisplayName(detail.name),
    value: detail.name,
    ...(grouped ? { group } : {}),
  });
  return [
    ...apiKey.map(option(t("modelRegistry.editor.providerGroupApiKey"))),
    ...subscriptions.map(option(t("modelRegistry.editor.providerGroupSubscription"))),
  ];
}

/** A provider as a reader knows it; the wire name stays the value. */
export function providerDisplayName(provider: string): string {
  return API_PROVIDER_NAMES[provider] ?? knownSubscriptionName(provider) ?? provider;
}

type ApiBaseExampleProvider = "anthropic" | "openai" | "responses";

function hasApiBaseExample(provider: string): provider is ApiBaseExampleProvider {
  return provider === "anthropic" || provider === "openai" || provider === "responses";
}

/**
 * The shape of an API base for a provider that has no default address of its
 * own: an example and what it must include. An OpenAI-compatible base carries
 * its version path, because the request path is added after the base as given.
 */
export function apiBaseExampleFor(provider: string): { readonly example: string; readonly hint: string } | null {
  if (!hasApiBaseExample(provider)) return null;
  return {
    example: t(`modelRegistry.connect.apiBaseExample.${provider}`),
    hint: t(`modelRegistry.connect.apiBaseHint.${provider}`),
  };
}
