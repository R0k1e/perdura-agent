import {
  ModelEntryView,
  type ModelEntryPatch,
  type ModelSettingsPatch,
  type ProviderDescriptor,
} from "@/generated/ui/schemas";
import type { ModelRegistryDraft } from "./modelRegistryDraft";

export function providerDetailForName(
  providerDetails: readonly ProviderDescriptor[],
  provider: string,
): ProviderDescriptor | null {
  const normalizedProvider = provider.trim();
  if (!normalizedProvider) {
    return null;
  }
  return providerDetails.find((detail) => detail.name === normalizedProvider) ?? null;
}

function defaultApiBaseForProvider(
  providerDetail: ProviderDescriptor | null,
): string {
  return providerDetail?.default_api_base_url ?? "";
}

/** The draft on another provider, keeping an API base the person stated themselves. */
export function draftWithProvider(
  draft: ModelRegistryDraft,
  provider: string,
  providerDetails: readonly ProviderDescriptor[],
): ModelRegistryDraft {
  const next = providerDetailForName(providerDetails, provider);
  const stated = draft.api_base.trim();
  const keepsDefault = stated === "" || stated === defaultApiBaseForProvider(providerDetailForName(providerDetails, draft.protocol));
  return {
    ...draft,
    protocol: provider,
    auth_mode: next?.auth_mode ?? null,
    api_base: keepsDefault ? defaultApiBaseForProvider(next) : draft.api_base,
  };
}

/**
 * A new draft opens on the provider's own default API base. Both surfaces that
 * create one — Settings' model list and Setup's model step — want that: the
 * field is editable, and an operator who has nothing to say about the endpoint
 * should not have to look one up.
 */
export function createModelRegistryDraft(args: {
  id: string;
  name: string;
  protocol: string;
  providerDetails: readonly ProviderDescriptor[];
}): ModelRegistryDraft {
  const providerDetail = providerDetailForName(args.providerDetails, args.protocol);
  return {
    id: args.id,
    model_id: args.name,
    model_name: "",
    protocol: args.protocol,
    api_base: defaultApiBaseForProvider(providerDetail),
    api_key: "",
    api_key_ref: "",
    auth_mode: null,
    auth_file: "",
    args: {},
    stream: true,
    context_window: 128000,
    input_price_per_1m: 0,
    output_price_per_1m: 0,
    reasoning_effort: null,
    supports_image_input: null,
    supports_pdf_input: null,
    supports_audio_input: null,
    supports_video_input: null,
  };
}

/** The drafts of the registry entries the Host sent; a scope without a registry has none. */
export function draftsFromModelEntries(entries: unknown, idPrefix: string): ModelRegistryDraft[] {
  if (!Array.isArray(entries)) return [];
  return ModelEntryView.array().parse(entries).map((entry, index) => {
    const { auth_file: authFile, ...args } = entry.args ?? {};
    return {
      ...entry,
      id: `${idPrefix}:${index}:${entry.model_id}:${entry.api_key_ref}`,
      api_key: "",
      auth_mode: null,
      auth_file: typeof authFile === "string" ? authFile : "",
      args: Object.fromEntries(Object.entries(args).map(([key, value]) => [key, String(value)])),
      reasoning_effort: entry.reasoning_effort ?? null,
      supports_image_input: entry.supports_image_input ?? null,
      supports_pdf_input: entry.supports_pdf_input ?? null,
      supports_audio_input: entry.supports_audio_input ?? null,
      supports_video_input: entry.supports_video_input ?? null,
    };
  });
}

export function modelEntryPatchFromDraft(
  model: ModelRegistryDraft,
  providerDetails: readonly ProviderDescriptor[],
): ModelEntryPatch {
  const args = Object.fromEntries(
    Object.entries(model.args)
      .map(([key, value]) => [key.trim(), value])
      .filter(([key]) => key.length > 0 && key !== "auth_file"),
  );
  if (model.auth_file.trim()) {
    args.auth_file = model.auth_file.trim();
  }
  return {
    model_id: model.model_id.trim(),
    model_name: model.model_name.trim() || undefined,
    protocol: model.protocol.trim(),
    api_base: model.api_base.trim() || defaultApiBaseForProvider(providerDetailForName(providerDetails, model.protocol)),
    api_key: model.api_key.trim() || null,
    api_key_ref: model.api_key_ref.trim() || null,
    stream: model.stream,
    context_window: model.context_window,
    input_price_per_1m: model.input_price_per_1m,
    output_price_per_1m: model.output_price_per_1m,
    args,
    reasoning_effort: model.reasoning_effort ?? undefined,
    supports_image_input: model.supports_image_input,
    supports_pdf_input: model.supports_pdf_input,
    supports_audio_input: model.supports_audio_input,
    supports_video_input: model.supports_video_input,
  };
}

export function modelSettingsPatchFromDrafts(
  defaultModelId: string,
  models: readonly ModelRegistryDraft[],
  providerDetails: readonly ProviderDescriptor[] = [],
): ModelSettingsPatch {
  return {
    default_model_id: defaultModelId.trim(),
    models: models.map((model) => modelEntryPatchFromDraft(model, providerDetails)),
  };
}
