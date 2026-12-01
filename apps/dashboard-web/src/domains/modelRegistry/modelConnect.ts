import type { DashboardModelFailureViewOutput, ProviderDescriptor, ProviderTestResponse, SetupCompletionView } from "@/generated/ui/schemas";
import { t } from "@/infra/i18n/t";
import type { ModelRegistryDraft } from "./modelRegistryDraft";
import { createModelRegistryDraft, modelEntryPatchFromDraft, providerDetailForName } from "./modelRegistryMappers";
import { modelIdFromModelName, uniqueModelId } from "./subscriptionImport";

/** What a connect form collects; a blank address falls back to the provider's own. */
export type ModelConnectFields = Readonly<{
  provider: string;
  modelName: string;
  /** The id the entry is saved under; blank takes one derived from the model name. */
  modelId: string;
  credential: string;
  apiBase: string;
  authFile: string;
}>;

/** The body of a transient model test, shared by every surface that tests a draft. */
export function providerTestRequest(draft: ModelRegistryDraft, providerDetails: readonly ProviderDescriptor[]) {
  return {
    model_entry: modelEntryPatchFromDraft(draft, providerDetails),
    auth_mode: providerDetailForName(providerDetails, draft.protocol)?.auth_mode ?? draft.auth_mode,
  };
}

/** A registry entry for a subscription login that holds no key of its own. */
export function subscriptionDraft(args: {
  idPrefix: string;
  modelName: string;
  provider: ProviderDescriptor;
  existing: readonly Pick<ModelRegistryDraft, "model_id">[];
  providerDetails: readonly ProviderDescriptor[];
}): ModelRegistryDraft {
  const modelId = uniqueModelId(args.modelName, args.existing.map((model) => model.model_id));
  return {
    ...createModelRegistryDraft({
      id: `${args.idPrefix}:subscription:${args.provider.name}:${modelId}`,
      name: modelId,
      protocol: args.provider.name,
      providerDetails: args.providerDetails,
    }),
    model_name: args.modelName,
    auth_mode: args.provider.auth_mode ?? null,
  };
}

/** A registry entry from a connect form. */
export function connectedDraft(args: {
  idPrefix: string;
  fields: ModelConnectFields;
  existing: readonly Pick<ModelRegistryDraft, "model_id">[];
  providerDetails: readonly ProviderDescriptor[];
}): ModelRegistryDraft {
  const modelName = args.fields.modelName.trim();
  const taken = args.existing.map((model) => model.model_id);
  const requested = args.fields.modelId.trim();
  const modelId = requested === "" || taken.includes(requested) ? uniqueModelId(requested === "" ? modelIdFromModelName(modelName) : requested, taken) : requested;
  const base = createModelRegistryDraft({
    id: `${args.idPrefix}:connected:${args.fields.provider}:${modelId}`,
    name: modelId,
    protocol: args.fields.provider,
    providerDetails: args.providerDetails,
  });
  const apiBase = args.fields.apiBase.trim();
  return {
    ...base,
    model_name: modelName,
    api_key: args.fields.credential.trim(),
    api_base: apiBase === "" ? base.api_base : apiBase,
    auth_file: args.fields.authFile.trim(),
    auth_mode: providerDetailForName(args.providerDetails, args.fields.provider)?.auth_mode ?? null,
  };
}

/**
 * A connect that failed: the sentence for its category, what to do next when
 * an action exists, and what the provider answered when it did.
 */
export type ConnectFailure = Readonly<{ line: string; action: string | null; details: DashboardModelFailureViewOutput | null }>;

/** A failure that carries only its sentence. */
export function connectFailureLine(line: string): ConnectFailure {
  return { line, action: null, details: null };
}

export function providerTestFailure(response: ProviderTestResponse): ConnectFailure {
  return { line: providerTestFailureLine(response), action: providerTestFailureAction(response), details: response.model_failure ?? null };
}

/** A setup completion that did not complete, worded from the model test that refused it. */
export function setupCompletionFailure(completion: SetupCompletionView): ConnectFailure {
  return completion.model_test == null ? connectFailureLine(t("modelRegistry.providerTest.failed")) : providerTestFailure(completion.model_test);
}

/**
 * The next step for a failed test, chosen by its code and the provider's kind of
 * credential. A refusal before any provider was called says it in its own line.
 */
export function providerTestFailureAction(response: ProviderTestResponse): string | null {
  const code = response.error_code ?? null;
  if (response.refusal != null || code === null) return null;
  if (code === "authentication_failed" && response.credential_mode === "local_subscription") return t("modelRegistry.providerTest.subscriptionAction.authentication_failed");
  return t(`modelRegistry.providerTest.action.${code}`);
}

/** One line for a refused test; the provider's own text stays with its caller. */
export function providerTestFailureLine(response: ProviderTestResponse): string {
  if (response.refusal != null) return t(`modelRegistry.providerTest.refusal.${response.refusal}`);
  const code = response.error_code ?? null;
  return t(code === null ? "modelRegistry.providerTest.failed" : `modelRegistry.providerTest.failure.${code}`);
}
