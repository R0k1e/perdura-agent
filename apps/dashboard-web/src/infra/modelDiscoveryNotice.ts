import type { ProviderErrorCodeOutput } from "@/generated/ui/schemas";
import { t } from "@/infra/i18n/t";

export type ModelDiscoveryFailure = {
  readonly error: string | null;
  readonly errorCode: ProviderErrorCodeOutput | null;
};

const NETWORK_ERROR_CODES: readonly ProviderErrorCodeOutput[] = [
  "timeout",
  "transport_failed",
];

/**
 * Single authority for how a failed model discovery reads to an operator.
 *
 * Both the setup surface and the model registry editor render through this, so
 * a rejected login never reaches the operator as a generic "unavailable".
 */
export function modelDiscoveryNotice(
  failure: ModelDiscoveryFailure | null,
): string | null {
  if (failure === null || failure.error === null) {
    return null;
  }
  const error = failure.error;
  if (failure.errorCode === "invalid_configuration") {
    return t("modelRegistry.editor.discoveryConfigurationError");
  }
  if (failure.errorCode === "authentication_failed") {
    return t("modelRegistry.editor.discoveryAuthError", { error });
  }
  if (failure.errorCode !== null && NETWORK_ERROR_CODES.includes(failure.errorCode)) {
    return t("modelRegistry.editor.discoveryNetworkError", { error });
  }
  return t("modelRegistry.editor.discoveryUnavailableError", { error });
}
