import { PlugsConnected } from "@phosphor-icons/react";
import { t } from "@/infra/i18n";
import type {
  DashboardPluginPortViewOutput,
  IMIngressMechanismOutput,
  PluginPortActivationPolicyOutput,
  PluginPortAuthOutput,
  PluginPortScopeOutput,
} from "@/generated/ui/schemas";
import {
  CapabilityFact,
  CapabilityNote,
  CapabilitySubsection,
  CapabilityUnavailable,
  SurfaceSection,
  SurfaceUnavailable,
} from "./CapabilityShapes";
import type { PluginSurfaceSectionProps } from "./pluginCapabilityModel";

// A port is the contract between the package backend and the iframe this same
// page previews, which is exactly why an operator reads it here.

const AUTH_LABEL_KEYS: Readonly<
  Record<
    PluginPortAuthOutput,
    | "plugins.detail.portAuthHostBridgeToken"
    | "plugins.detail.portAuthAccess"
    | "plugins.detail.portAuthInternal"
  >
> = {
  host_bridge_token: "plugins.detail.portAuthHostBridgeToken",
  access: "plugins.detail.portAuthAccess",
  internal: "plugins.detail.portAuthInternal",
};

const SCOPE_LABEL_KEYS: Readonly<
  Record<
    PluginPortScopeOutput,
    | "plugins.detail.portScopeInstance"
    | "plugins.scope.context"
  >
> = {
  instance: "plugins.detail.portScopeInstance",
  context: "plugins.scope.context",
};

const ACTIVATION_LABEL_KEYS: Readonly<
  Record<
    PluginPortActivationPolicyOutput,
    "plugins.detail.portActivationRequired" | "plugins.detail.portActivationSystem"
  >
> = {
  required: "plugins.detail.portActivationRequired",
  system: "plugins.detail.portActivationSystem",
};

const INGRESS_LABEL_KEYS: Readonly<
  Record<
    IMIngressMechanismOutput,
    | "plugins.detail.imIngressWebhook"
    | "plugins.detail.imIngressPolling"
    | "plugins.detail.imIngressLongLivedStream"
    | "plugins.detail.imIngressCron"
    | "plugins.detail.imIngressImapIdle"
    | "plugins.detail.imIngressFileWatch"
  >
> = {
  webhook: "plugins.detail.imIngressWebhook",
  polling: "plugins.detail.imIngressPolling",
  long_lived_stream: "plugins.detail.imIngressLongLivedStream",
  cron: "plugins.detail.imIngressCron",
  imap_idle: "plugins.detail.imIngressImapIdle",
  file_watch: "plugins.detail.imIngressFileWatch",
};

function imCapabilityLabels(port: DashboardPluginPortViewOutput): readonly string[] {
  return [
    ...(port.im_inbound_supported ? [t("plugins.detail.portIMInbound")] : []),
    ...(port.im_outbound_supported ? [t("plugins.detail.portIMOutbound")] : []),
    ...(port.im_attachment_supported ? [t("plugins.detail.portIMAttachment")] : []),
    ...(port.im_reply_addressable
      ? [t("plugins.detail.portIMReplyAddressable")]
      : []),
    ...port.im_ingress_mechanisms.map((mechanism) => t(INGRESS_LABEL_KEYS[mechanism])),
  ];
}

function PortFacts({ port }: { port: DashboardPluginPortViewOutput }) {
  const imCapabilities = imCapabilityLabels(port);
  return (
    <>
      {port.description === "" ? null : (
        <CapabilityFact name={<code>{port.name}</code>} value={port.description} />
      )}
      <CapabilityFact
        name={t("plugins.detail.portAuthMode")}
        value={t(AUTH_LABEL_KEYS[port.auth_mode])}
      />
      <CapabilityFact
        name={t("plugins.detail.portScope")}
        value={t(SCOPE_LABEL_KEYS[port.scope])}
      />
      <CapabilityFact
        name={t("plugins.detail.portActivation")}
        value={t(ACTIVATION_LABEL_KEYS[port.activation_policy])}
      />
      {/* Declared names, never resolvable references: no registry maps them to a
          schema, so the page shows the name and says nothing more. */}
      {port.input_schema_ref === "" ? null : (
        <CapabilityFact
          name={t("plugins.detail.portInputSchema")}
          value={<code>{port.input_schema_ref}</code>}
        />
      )}
      {port.output_schema_ref === "" ? null : (
        <CapabilityFact
          name={t("plugins.detail.portOutputSchema")}
          value={<code>{port.output_schema_ref}</code>}
        />
      )}
      {imCapabilities.length === 0 ? null : (
        <CapabilityFact
          name={t("plugins.detail.portIMCapabilities")}
          value={imCapabilities.join(", ")}
        />
      )}
    </>
  );
}

export function PortSurfaceSection({ ports }: PluginSurfaceSectionProps) {
  const declared = ports.ports;
  const showsSchemaNote = declared.some(
    (port) => port.input_schema_ref !== "" || port.output_schema_ref !== "",
  );
  return (
    <SurfaceSection
      count={declared.length === 0 ? null : declared.length}
      icon={<PlugsConnected aria-hidden="true" size={16} />}
      surface="port"
    >
      {ports.status === "loading" ? (
        <CapabilityUnavailable reason={t("plugins.detail.portsLoading")} />
      ) : null}
      {ports.status === "error" ? (
        <CapabilityUnavailable reason={t("plugins.detail.portsError")} />
      ) : null}
      {ports.status === "ready" && declared.length === 0 ? (
        <SurfaceUnavailable surface="port" />
      ) : null}
      {declared.map((port) => (
        <CapabilitySubsection key={port.name} label={port.name}>
          <PortFacts port={port} />
        </CapabilitySubsection>
      ))}
      {showsSchemaNote ? (
        <CapabilityNote>{t("plugins.detail.portSchemaRefNote")}</CapabilityNote>
      ) : null}
    </SurfaceSection>
  );
}
