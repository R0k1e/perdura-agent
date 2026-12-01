import type {
  ModelEntryPatch,
  ModelEntryViewOutput,
  ModelSettingsPatch,
  ProviderDescriptor,
  ReasoningEffort,
} from "@/generated/ui/schemas";
import type { ModelRegistryDraft } from "./modelRegistryDraft";

const REASONING_EFFORTS: readonly ReasoningEffort[] = [
  "low",
  "medium",
  "high",
  "xhigh",
  "max",
];

export function parseReasoningEffort(value: unknown): ReasoningEffort | null {
  return REASONING_EFFORTS.find((effort) => effort === value) ?? null;
}

export function parseOptionalBoolean(value: unknown): boolean | null {
  if (value === true || value === false) {
    return value;
  }
  return null;
}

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

export function defaultApiBaseForProvider(
  providerDetail: ProviderDescriptor | null,
): string {
  return providerDetail?.default_api_base_url ?? "";
}

export function effectiveApiBaseForDraft(
  draft: Pick<ModelRegistryDraft, "api_base" | "protocol">,
  providerDetails: readonly ProviderDescriptor[],
): string {
  const configuredApiBase = draft.api_base.trim();
  if (configuredApiBase) {
    return configuredApiBase;
  }
  return defaultApiBaseForProvider(providerDetailForName(providerDetails, draft.protocol));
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

export function draftFromModelEntry(args: {
  id: string;
  model: ModelEntryViewOutput;
}): ModelRegistryDraft {
  return {
    id: args.id,
    api_base: args.model.api_base,
    api_key: "",
    api_key_ref: args.model.api_key_ref,
    auth_mode: null,
    ...draftArguments(args.model.args ?? {}),
    context_window: args.model.context_window,
    input_price_per_1m: args.model.input_price_per_1m,
    model_id: args.model.model_id,
    model_name: args.model.model_name ?? "",
    output_price_per_1m: args.model.output_price_per_1m,
    protocol: args.model.protocol,
    stream: args.model.stream,
    reasoning_effort: args.model.reasoning_effort ?? null,
    supports_image_input: parseOptionalBoolean(args.model.supports_image_input),
    supports_pdf_input: parseOptionalBoolean(args.model.supports_pdf_input),
    supports_audio_input: parseOptionalBoolean(args.model.supports_audio_input),
    supports_video_input: parseOptionalBoolean(args.model.supports_video_input),
  };
}

export function draftsFromUnknownModelSettingsValue(
  value: unknown,
  idPrefix: string,
): ModelRegistryDraft[] {
  if (!Array.isArray(value)) {
    return [];
  }
  return value.flatMap((item, index) => {
    if (!isRecord(item)) {
      return [];
    }
    const modelId = typeof item.model_id === "string" ? item.model_id : "";
    const modelName = typeof item.model_name === "string" ? item.model_name : "";
    const protocol = typeof item.protocol === "string" ? item.protocol : "";
    const apiBase = typeof item.api_base === "string" ? item.api_base : "";
    const apiKeyRef = typeof item.api_key_ref === "string" ? item.api_key_ref : "";
    const stream = item.stream === undefined ? true : item.stream === true;
    const contextWindow =
      typeof item.context_window === "number" ? item.context_window : 0;
    const inputPrice =
      typeof item.input_price_per_1m === "number" ? item.input_price_per_1m : 0;
    const outputPrice =
      typeof item.output_price_per_1m === "number" ? item.output_price_per_1m : 0;
    const rawArgs = isRecord(item.args) ? item.args : {};
    return [{
      id: `${idPrefix}:${index}:${modelId || protocol || "untitled"}:${apiKeyRef}`,
      api_base: apiBase,
      api_key: "",
      api_key_ref: apiKeyRef,
      auth_mode: null,
      ...draftArguments(rawArgs),
      context_window: contextWindow,
      input_price_per_1m: inputPrice,
      model_id: modelId,
      model_name: modelName,
      output_price_per_1m: outputPrice,
      protocol,
      stream,
      reasoning_effort: parseReasoningEffort(item.reasoning_effort),
      supports_image_input: parseOptionalBoolean(item.supports_image_input),
      supports_pdf_input: parseOptionalBoolean(item.supports_pdf_input),
      supports_audio_input: parseOptionalBoolean(item.supports_audio_input),
      supports_video_input: parseOptionalBoolean(item.supports_video_input),
    }];
  });
}

function draftArguments(rawArgs: Readonly<Record<string, unknown>>): Pick<ModelRegistryDraft, "auth_file" | "args"> {
  return {
    auth_file: typeof rawArgs.auth_file === "string" ? rawArgs.auth_file : "",
    args: Object.fromEntries(
      Object.entries(rawArgs)
        .filter(([key]) => key !== "auth_file")
        .map(([key, value]) => [key, String(value)]),
    ),
  };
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
    api_base: effectiveApiBaseForDraft(model, providerDetails),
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

function isRecord(value: unknown): value is Record<string, unknown> {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}
