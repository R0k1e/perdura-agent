import { Text } from "@/primitives/StyleUtilities";
import { Plugs } from "@phosphor-icons/react";
import type { ReactNode } from "react";
import { t } from "@/infra/i18n";
import type {
  AccountUsageAccessModeOutput,
  DashboardPluginProviderCapabilityViewOutput,
  ProviderCredentialModeOutput,
  ProviderMediaCapabilityOutput,
} from "@/generated/ui/schemas";
import {
  CapabilityFact,
  CapabilityRow,
  CapabilityRowList,
  CapabilitySubsection,
  SurfaceSection,
  SurfaceUnavailable,
} from "./CapabilityShapes";
import type { PluginSurfaceSectionProps } from "./pluginCapabilityModel";

// The response carries every serializable field of ProviderSpec and of each
// ProviderCapability, including the three bits standing in for callables that
// cannot cross the contract boundary. All of it renders: a row that expanded to
// one identifier chip disclosed nothing the collapsed row had not already said.

const CREDENTIAL_MODE_LABEL_KEYS: Readonly<
  Record<
    ProviderCredentialModeOutput,
    "plugins.detail.credentialModeApiKey" | "plugins.detail.credentialModeLocalSubscription"
  >
> = {
  api_key: "plugins.detail.credentialModeApiKey", // pragma: allowlist secret
  local_subscription: "plugins.detail.credentialModeLocalSubscription",
};

const ACCOUNT_USAGE_LABEL_KEYS: Readonly<
  Record<
    AccountUsageAccessModeOutput,
    | "plugins.detail.accountUsageNone"
    | "plugins.detail.accountUsageApiKey"
    | "plugins.detail.accountUsageLocalSubscription"
  >
> = {
  none: "plugins.detail.accountUsageNone",
  api_key: "plugins.detail.accountUsageApiKey", // pragma: allowlist secret
  local_subscription: "plugins.detail.accountUsageLocalSubscription",
};

function supportLabel(supported: boolean): string {
  return supported ? t("plugins.detail.supported") : t("plugins.detail.notSupported");
}

function mediaCapabilityLabel(capability: ProviderMediaCapabilityOutput): string {
  return t("plugins.detail.providerMediaCapability", {
    model: capability.model,
    accepts: capability.accepts.join(", "),
    produces: capability.produces.join(", "),
  });
}

/**
 * Whether the catalog identifiers say anything the routing identifiers have not
 * already said. A spec that offers everything it routes declares the two sets
 * equal, and a second row repeating that value states no second fact — it puts
 * one value under two labels and leaves the reader to find the difference that
 * is not there.
 */
function catalogNamesWorthStating(
  routable: readonly string[],
  catalog: readonly string[],
): boolean {
  if (catalog.length === 0) {
    return false;
  }
  if (catalog.length !== routable.length) {
    return true;
  }
  const routableNames = new Set(routable);
  return catalog.some((name) => !routableNames.has(name));
}

/** A fact that is only a fact when the backend actually declared it. */
function OptionalFact({ name, value }: { name: string; value: ReactNode }) {
  if (value === null || value === undefined || value === "") {
    return null;
  }
  return <CapabilityFact name={name} value={value} />;
}

function CapabilityFacts({
  capability,
}: {
  capability: DashboardPluginProviderCapabilityViewOutput;
}) {
  return (
    <>
      <CapabilityFact
        name={t("plugins.detail.providerCredentialMode")}
        value={t(CREDENTIAL_MODE_LABEL_KEYS[capability.credential_mode])}
      />
      <OptionalFact name={t("plugins.detail.providerAuthLabel")} value={capability.auth_label} />
      <OptionalFact name={t("plugins.detail.providerAuthCopy")} value={capability.auth_copy} />
      {capability.requires_api_key === null || capability.requires_api_key === undefined ? null : (
        <CapabilityFact
          name={t("plugins.detail.providerRequiresApiKey")}
          value={supportLabel(capability.requires_api_key)}
        />
      )}
      {capability.accepts_auth_file === null || capability.accepts_auth_file === undefined ? null : (
        <CapabilityFact
          name={t("plugins.detail.providerAcceptsAuthFile")}
          value={supportLabel(capability.accepts_auth_file)}
        />
      )}
      <CapabilityFact
        name={t("plugins.detail.providerAccountUsage")}
        value={t(ACCOUNT_USAGE_LABEL_KEYS[capability.account_usage_access_mode])}
      />
      <OptionalFact name={t("plugins.detail.providerLoginHint")} value={capability.login_hint} />
      <OptionalFact
        name={t("plugins.detail.providerQuickSetupHint")}
        value={capability.quick_setup_hint}
      />
      {capability.media_capabilities.length === 0 ? null : (
        <CapabilityFact
          name={t("plugins.detail.providerMedia")}
          value={
            <>
              {capability.media_capabilities.map((media) => (
                <span key={`${media.model}:${media.accepts.join(",")}`}>
                  {mediaCapabilityLabel(media)}
                </span>
              ))}
            </>
          }
        />
      )}
      <CapabilityFact
        name={t("plugins.detail.providerPromptCache")}
        value={supportLabel(capability.supports_prompt_cache)}
      />
      <CapabilityFact
        name={t("plugins.detail.providerServerSideSearch")}
        value={supportLabel(capability.supports_server_side_search)}
      />
      <CapabilityFact
        name={t("plugins.detail.providerModelListing")}
        value={supportLabel(capability.provides_model_listing)}
      />
      <CapabilityFact
        name={t("plugins.detail.providerAuthStatus")}
        value={supportLabel(capability.provides_auth_status)}
      />
      <OptionalFact
        name={t("plugins.detail.providerDebugBaseUrl")}
        value={
          capability.debug_default_base_url === null ||
          capability.debug_default_base_url === undefined ? null : (
            <code>{capability.debug_default_base_url}</code>
          )
        }
      />
      <OptionalFact
        name={t("plugins.detail.providerDebugRequestPath")}
        value={<code>{capability.debug_request_path}</code>}
      />
    </>
  );
}

export function ProviderSurfaceSection({ detail }: PluginSurfaceSectionProps) {
  const providers = detail.providers;
  return (
    <SurfaceSection
      count={providers.length === 0 ? null : providers.length}
      icon={<Plugs aria-hidden="true" size={16} />}
      surface="provider"
    >
      {providers.length === 0 ? <SurfaceUnavailable surface="provider" /> : null}
      {providers.length === 0 ? null : (
        <CapabilityRowList>
          {providers.map((provider) => {
            // Whether opening this row would show anything at all: a caret
            // promises a body, and a provider whose own fields, catalog names,
            // tokenizer and capabilities are all absent has none to show.
            const hasBody =
              provider.provider_names.length > 0 ||
              catalogNamesWorthStating(
                provider.provider_names,
                provider.catalog_provider_names,
              ) ||
              provider.tokenizer_label.trim() !== "" ||
              provider.capabilities.length > 0;
            return (
              <CapabilityRow
                body={
                  hasBody ? (
                    <>
                      {provider.provider_names.length === 0 ? null : (
                        <CapabilityFact
                          name={t("plugins.detail.providerNames")}
                          value={<code>{provider.provider_names.join(", ")}</code>}
                        />
                      )}
                      {catalogNamesWorthStating(
                        provider.provider_names,
                        provider.catalog_provider_names,
                      ) ? (
                        <CapabilityFact
                          name={t("plugins.detail.providerCatalogNames")}
                          value={<code>{provider.catalog_provider_names.join(", ")}</code>}
                        />
                      ) : null}
                      <OptionalFact
                        name={t("plugins.detail.providerTokenizer")}
                        value={provider.tokenizer_label}
                      />
                      {provider.capabilities.map((capability) => (
                        <CapabilitySubsection
                          key={capability.provider_name}
                          label={capability.provider_name}
                        >
                          <CapabilityFacts capability={capability} />
                        </CapabilitySubsection>
                      ))}
                    </>
                  ) : undefined
                }
                description={provider.description}
                key={provider.name}
                name={provider.name}
                trailing={
                  provider.capabilities.length === 0 ? undefined : (
                    <Text role="supporting" className="plugin-capability-note">
                      {t("plugins.detail.providerCapabilityCount", {
                        count: String(provider.capabilities.length),
                      })}
                    </Text>
                  )
                }
              />
            );
          })}
        </CapabilityRowList>
      )}
    </SurfaceSection>
  );
}
