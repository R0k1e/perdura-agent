import { Cluster, Grid, Text } from "@/primitives/StyleUtilities";
import { Wrench } from "@phosphor-icons/react";
import { t } from "@/infra/i18n";
import type { HandleLifecycleKindOutput } from "@/generated/ui/schemas";
import {
  CapabilityRow,
  CapabilityRowList,
  CapabilitySubsection,
  SurfaceSection,
  SurfaceUnavailable,
} from "./CapabilityShapes";
import type { PluginDetail, PluginSurfaceSectionProps } from "./pluginCapabilityModel";

// Tools and the Handles they return read together, because a Handle is a
// Tool's declared return type and reaches the Registry through the Tool surface
// declaration. A Handle is therefore not a surface of its own.

type Tool = PluginDetail["tools"][number];
type Handle = PluginDetail["handles"][number];
type HandleProtocol = Handle["protocols"][number];

const LIFECYCLE_LABEL_KEYS: Readonly<
  Record<
    HandleLifecycleKindOutput,
    | "plugins.detail.lifecycleResource"
    | "plugins.detail.lifecycleDurableControl"
    | "plugins.detail.lifecycleLogicalView"
  >
> = {
  resource: "plugins.detail.lifecycleResource",
  durable_control: "plugins.detail.lifecycleDurableControl",
  logical_view: "plugins.detail.lifecycleLogicalView",
};

const PROTOCOL_LABEL_KEYS = {
  async_result: "plugins.detail.protocolAsyncResult",
  cancellable: "plugins.detail.protocolCancellable",
  observable: "plugins.detail.protocolObservable",
  historical: "plugins.detail.protocolHistorical",
  message_endpoint: "plugins.detail.protocolMessageEndpoint",
  interaction_endpoint: "plugins.detail.protocolInteractionEndpoint",
  reply_anchor: "plugins.detail.protocolReplyAnchor",
  session: "plugins.detail.protocolSession",
} as const;

function qualifiedToolName(tool: Tool): string {
  if (tool.module === "") {
    return tool.name;
  }
  return `${tool.module}.${tool.name}`;
}

function protocolLabel(protocol: HandleProtocol): string {
  return t(PROTOCOL_LABEL_KEYS[protocol.kind]);
}

// Signed tools first. A package may register tools whose signature the agent
// never sees in its prompt (it reads them through info()), and listing those
// first puts the least actionable rows at the top.
function toolsInReadingOrder(tools: PluginDetail["tools"]): PluginDetail["tools"] {
  return [
    ...tools.filter((tool) => tool.tier === "signed"),
    ...tools.filter((tool) => tool.tier !== "signed"),
  ];
}

function ToolRows({ handles, tools }: { handles: PluginDetail["handles"]; tools: PluginDetail["tools"] }) {
  return (
    <CapabilityRowList>
      {toolsInReadingOrder(tools).map((tool) => {
        // Driven by the Tool's own declaration, not by whether a matching
        // Resource row exists: a declared return type is a fact about the Tool
        // either way.
        const returnsHandle = tool.handle_type !== "";
        const matchingHandle = handles.find(
          (handle) => handle.handle_type === tool.handle_type,
        );
        return (
          <CapabilityRow
            body={
              <>
                <pre className="plugin-capability-signature">{tool.signature}</pre>
                {matchingHandle === undefined ? null : (
                  <Grid as="p" columns="implicit" align="center" gap="normal" className="perdura-text-metadata plugin-capability-relation">
                    <span>
                      {t("plugins.detail.toolCreatesHandle", {
                        handle: matchingHandle.handle_type,
                      })}
                    </span>
                    <span aria-hidden="true" className="plugin-capability-relation-line" />
                  </Grid>
                )}
              </>
            }
            description={tool.description}
            key={qualifiedToolName(tool)}
            name={qualifiedToolName(tool)}
            trailing={
              <>
                {tool.tier === "signed" ? null : (
                  <Text role="supporting" className="plugin-capability-note">
                    {t("plugins.detail.notInAgentPrompt")}
                  </Text>
                )}
                {returnsHandle ? (
                  <span className="chip chip--mono">{tool.handle_type}</span>
                ) : null}
              </>
            }
          />
        );
      })}
    </CapabilityRowList>
  );
}

function HandleRows({
  handles,
  tools,
}: {
  handles: PluginDetail["handles"];
  tools: PluginDetail["tools"];
}) {
  return (
    <CapabilityRowList>
      {handles.map((handle) => {
        const creatingTools = tools
          .filter((tool) => tool.handle_type === handle.handle_type)
          .map(qualifiedToolName);
        const hasBody =
          creatingTools.length > 0 ||
          handle.protocols.length > 0 ||
          handle.methods.length > 0;
        return (
          <CapabilityRow
            body={
              hasBody ? (
                <>
                  {creatingTools.length === 0 ? null : (
                    <Grid as="p" columns="implicit" align="center" gap="normal" className="perdura-text-metadata plugin-capability-relation">
                      <span>
                        {t("plugins.detail.handleCreatedBy", {
                          tools: creatingTools.join(", "),
                        })}
                      </span>
                      <span aria-hidden="true" className="plugin-capability-relation-line" />
                    </Grid>
                  )}
                  {/* An absent protocol set is absent, not null. */}
                  {handle.protocols.length === 0 ? null : (
                    <Cluster className="plugin-capability-protocols">
                      <span className="kicker">{t("plugins.detail.handleProtocols")}</span>
                      {handle.protocols.map((protocol) => (
                        <span className="chip chip--soft" key={protocol.kind}>
                          {protocolLabel(protocol)}
                        </span>
                      ))}
                    </Cluster>
                  )}
                  {handle.methods.length === 0 ? null : (
                    <Grid columns="single" className="plugin-capability-method-block">
                      <span className="kicker">{t("plugins.detail.handleMethods")}</span>
                      {/* DISCLOSURE-RULES-002: disclosure is decided once per
                          Handle type (its declared tier), not per method --
                          every method of a "resident" Handle carries its
                          signature in the Agent prompt, and every method of a
                          "chain" Handle carries its name alone. */}
                      <Grid as="ul" columns="single" gap="loose" className="plugin-capability-method-list">
                        {handle.methods.map((method) => (
                          <Grid as="li" columns="implicit" gap="tight" className="plugin-capability-method" key={method.name}>
                            <Grid align="baseline" columns="implicit" gap="normal" className="plugin-capability-method-head">
                              <code className="plugin-capability-method-name">
                                {`${handle.visible_prefix}.${method.name}`}
                              </code>
                              <Text role="supporting" className="plugin-capability-method-description">
                                {method.description}
                              </Text>
                              {handle.tier === "resident" ? null : (
                                <Text role="supporting" className="plugin-capability-note">
                                  {t("plugins.detail.notInAgentPrompt")}
                                </Text>
                              )}
                            </Grid>
                            <pre className="plugin-capability-signature">{method.signature}</pre>
                          </Grid>
                        ))}
                      </Grid>
                    </Grid>
                  )}
                </>
              ) : undefined
            }
            description={handle.description}
            key={handle.handle_type}
            name={handle.handle_type}
            trailing={
              <Text role="supporting" className="plugin-capability-note">
                {t(LIFECYCLE_LABEL_KEYS[handle.lifecycle_kind])}
              </Text>
            }
          />
        );
      })}
    </CapabilityRowList>
  );
}

export function ToolSurfaceSection({ detail }: PluginSurfaceSectionProps) {
  const count = detail.tools.length + detail.handles.length;
  return (
    <SurfaceSection
      count={count === 0 ? null : count}
      icon={<Wrench aria-hidden="true" size={16} />}
      surface="tool"
    >
      {count === 0 ? <SurfaceUnavailable surface="tool" /> : null}
      {detail.tools.length === 0 ? null : (
        <ToolRows handles={detail.handles} tools={detail.tools} />
      )}
      {detail.handles.length === 0 ? null : (
        <CapabilitySubsection label={t("plugins.detail.sectionHandles")}>
          <HandleRows handles={detail.handles} tools={detail.tools} />
        </CapabilitySubsection>
      )}
    </SurfaceSection>
  );
}
