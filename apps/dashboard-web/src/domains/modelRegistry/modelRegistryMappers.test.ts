import { describe, expect, it } from "vitest";
import type { ModelEntryViewOutput, ProviderDescriptor } from "@/generated/ui/schemas";
import {
  createModelRegistryDraft,
  draftFromModelEntry,
  draftsFromUnknownModelSettingsValue,
  modelSettingsPatchFromDrafts,
} from "./modelRegistryMappers";

const providerDetails: ProviderDescriptor[] = [
  {
    name: "openai",
    auth_mode: "api_key",
    default_api_base_url: "https://api.openai.com/v1",
    auth_label: "API key",
    auth_copy: "Use a direct HTTPS endpoint and API key.",
    requires_api_key: true,
    accepts_auth_file: false,
    account_usage_access_mode: "api_key",
  },
];

function viewEntry(
  overrides: Partial<ModelEntryViewOutput> = {},
): ModelEntryViewOutput {
  return {
    model_id: "gpt-5.5",
    model_name: "gpt-5.5",
    protocol: "openai",
    api_base: "https://api.openai.com/v1",
    api_key_ref: "PERDURA_MODEL_GPT_5_5_API_KEY", // pragma: allowlist secret
    stream: true,
    context_window: 128000,
    input_price_per_1m: 0,
    output_price_per_1m: 0,
    args: {},
    reasoning_effort: null,
    supports_image_input: null,
    supports_pdf_input: null,
    supports_audio_input: null,
    supports_video_input: null,
    ...overrides,
  };
}

describe("modelRegistryMappers capability statements", () => {
  it("keeps the authentication file exclusively in its dedicated draft field", () => {
    const model = viewEntry({ args: { auth_file: "/tmp/login.json", temperature: "0.5" } });
    for (const draft of [
      draftFromModelEntry({ id: "model", model }),
      ...draftsFromUnknownModelSettingsValue([model], "model"),
    ]) {
      expect(draft.auth_file).toBe("/tmp/login.json");
      expect(draft.args).toEqual({ temperature: "0.5" });
      const cleared = modelSettingsPatchFromDrafts(model.model_id, [{ ...draft, auth_file: "" }], providerDetails);
      expect(cleared.models[0]?.args).toEqual({ temperature: "0.5" });
    }
  });

  it("starts a new draft with unspecified media statements", () => {
    const draft = createModelRegistryDraft({
      id: "model-1",
      name: "gpt-5.5",
      protocol: "openai",
      providerDetails,
    });
    const patch = modelSettingsPatchFromDrafts(draft.model_id, [draft], providerDetails);

    expect(patch.models[0]).toMatchObject({
      supports_image_input: null,
      supports_pdf_input: null,
      supports_audio_input: null,
      supports_video_input: null,
    });
  });

  it("round-trips true, false, and null for each media capability", () => {
    const combinations = [
      {
        supports_image_input: false,
        supports_pdf_input: null,
        supports_audio_input: true,
        supports_video_input: null,
      },
      {
        supports_image_input: null,
        supports_pdf_input: true,
        supports_audio_input: false,
        supports_video_input: true,
      },
      {
        supports_image_input: true,
        supports_pdf_input: false,
        supports_audio_input: null,
        supports_video_input: false,
      },
    ] as const;

    for (const stated of combinations) {
      const draft = draftFromModelEntry({
        id: "model-1",
        model: viewEntry(stated),
      });
      const patch = modelSettingsPatchFromDrafts("gpt-5.5", [draft], providerDetails);
      expect(patch.models[0]).toMatchObject(stated);
    }
  });

  it("reads the three statements from a raw settings value", () => {
    const drafts = draftsFromUnknownModelSettingsValue(
      [
        {
          model_id: "stated",
          model_name: "stated",
          protocol: "openai",
          api_base: "https://api.openai.com/v1",
          api_key_ref: "PERDURA_MODEL_STATED_API_KEY", // pragma: allowlist secret
          stream: true,
          context_window: 128000,
          input_price_per_1m: 0,
          output_price_per_1m: 0,
          args: {},
          supports_image_input: true,
          supports_pdf_input: false,
          supports_audio_input: true,
          supports_video_input: false,
        },
        {
          model_id: "omitted",
          model_name: "omitted",
          protocol: "openai",
          api_base: "https://api.openai.com/v1",
          api_key_ref: "PERDURA_MODEL_OMITTED_API_KEY", // pragma: allowlist secret
          stream: true,
          context_window: 128000,
          input_price_per_1m: 0,
          output_price_per_1m: 0,
          args: {},
        },
      ],
      "settings-model",
    );
    const patch = modelSettingsPatchFromDrafts("stated", drafts, providerDetails);

    expect(patch.models[0]).toMatchObject({
      model_id: "stated",
      supports_image_input: true,
      supports_pdf_input: false,
      supports_audio_input: true,
      supports_video_input: false,
    });
    expect(patch.models[1]).toMatchObject({
      model_id: "omitted",
      supports_image_input: null,
      supports_pdf_input: null,
      supports_audio_input: null,
      supports_video_input: null,
    });
  });
});
