import type { DashboardScopedSettingsDocumentView, SecretDecisionRequest } from "@/generated/ui/schemas";
import { decideInstanceSecretEndpointUiApiV1SettingsInstanceSecretsKeyPatch, decideContextSecretEndpointUiApiV1ContextsContextIdSecretsKeyPatch } from "@/generated/ui/client";
import type { ApiClient } from "@/infra/platform/apiClient";
import { mutationRequestOptions, type MutationIntent } from "@/infra/platform/mutationIntent";

export type SecretWriteTarget =
  | { scope: "instance" }
  | { scope: "context"; contextId: string; revision: number };

export function resolveSecretWriteTarget(document: DashboardScopedSettingsDocumentView): SecretWriteTarget {
  if (document.read_only || document.inference_id != null) throw new Error("Frozen settings have no secret mutation capability");
  if (document.scope === "instance") return { scope: "instance" };
  if (document.context_id == null || document.revision == null) throw new Error("A secret decision requires its explicit Context owner and observed revision");
  return { scope: "context", contextId: document.context_id, revision: document.revision };
}

export async function decideSecretAtScope(api: ApiClient, intent: MutationIntent<{ target: SecretWriteTarget; key: string; request: SecretDecisionRequest }>) {
  const { target, key, request } = intent;
  if (target.scope === "instance") {
    if (request.decision === "disable") throw new Error("Instance secret settings do not support disablement");
    await decideInstanceSecretEndpointUiApiV1SettingsInstanceSecretsKeyPatch(key, request, mutationRequestOptions(intent), api.fetch);
    return;
  }
  return await decideContextSecretEndpointUiApiV1ContextsContextIdSecretsKeyPatch(target.contextId, key, { ...request, expected_revision: target.revision }, mutationRequestOptions(intent), api.fetch);
}
