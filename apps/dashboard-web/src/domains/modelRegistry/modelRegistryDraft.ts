import type { ProviderCredentialMode, ReasoningEffort } from "@/generated/ui/schemas";
import { providerDisplayName } from "./subscriptionImport";

export type ModelRegistryDraft = {
  id: string;
  model_id: string;
  model_name: string;
  protocol: string;
  api_base: string;
  api_key: string;
  api_key_ref: string;
  auth_mode: ProviderCredentialMode | null;
  auth_file: string;
  args: Record<string, string>;
  stream: boolean;
  context_window: number;
  input_price_per_1m: number;
  output_price_per_1m: number;
  reasoning_effort: ReasoningEffort | null;
  supports_image_input: boolean | null;
  supports_pdf_input: boolean | null;
  supports_audio_input: boolean | null;
  supports_video_input: boolean | null;
};

export function displayModelLabel(
  model: Pick<ModelRegistryDraft, "model_id" | "protocol">,
  duplicateNames: ReadonlySet<string>,
): string {
  const trimmedName = model.model_id.trim();
  if (!trimmedName) {
    return "Untitled model";
  }
  if (!duplicateNames.has(trimmedName)) {
    return trimmedName;
  }
  const protocol = model.protocol.trim();
  return protocol ? `${trimmedName} · ${providerDisplayName(protocol)}` : trimmedName;
}
