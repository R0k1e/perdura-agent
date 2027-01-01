import { Row, Text } from "@/primitives/StyleUtilities";
import { Compass } from "@phosphor-icons/react";
import { t } from "@/infra/i18n";
import type {
  MessageDefinitionSchemaOutput,
  MessagePayloadFieldOutput,
  MessagePayloadModelOutput,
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

// Guides and the Messages they guide read together: a guide names a Message as
// its trigger, and a Message definition is what that Message carries. Neither is
// a surface of its own — the package declares the message_guide surface, and the
// definitions belong to the same conversation.

/**
 * What one Message carries, in the one line a collapsed row gets: its top-level
 * field names. The Message's scope is not among them — it is a function of the
 * binding scope this page already displays, so printing it here would state one
 * fact twice and spend the row's only line doing it.
 */
function payloadFieldNames(definition: MessageDefinitionSchemaOutput): string {
  return definition.top_level_fields.map((field) => field.name).join(", ");
}

function fieldRequirement(field: MessagePayloadFieldOutput): string {
  return field.required ? t("plugins.detail.fieldRequired") : t("plugins.detail.fieldOptional");
}

function PayloadFieldRows({ fields }: { fields: readonly MessagePayloadFieldOutput[] }) {
  return (
    <CapabilityRowList>
      {fields.map((field) => (
        <CapabilityRow
          description={field.description}
          key={field.name}
          name={field.name}
          trailing={
            <>
              <span className="chip chip--mono">{field.type}</span>
              <Text role="supporting" className="plugin-capability-note">{fieldRequirement(field)}</Text>
            </>
          }
        />
      ))}
    </CapabilityRowList>
  );
}

/**
 * What one referenced type declares. A model lists its own fields; an enum lists
 * the values it admits, which is the only thing that makes naming it useful.
 */
function PayloadModelBody({ model }: { model: MessagePayloadModelOutput }) {
  if (model.values.length > 0) {
    return (
      <CapabilityFact
        name={t("plugins.detail.enumMembers")}
        value={
          <Row as="span" gap="tight-normal" className="plugin-capability-enum-values">
            {model.values.map((value) => (
              <code key={String(value)}>{String(value)}</code>
            ))}
          </Row>
        }
      />
    );
  }
  return (
    <>
      {model.fields.map((field) => (
        <CapabilityFact
          key={field.name}
          name={<code>{field.name}</code>}
          value={
            <>
              <span>{field.type}</span>
              <Text role="supporting" className="plugin-capability-note">{fieldRequirement(field)}</Text>
              {field.description === "" ? null : <span>{field.description}</span>}
            </>
          }
        />
      ))}
    </>
  );
}

export function MessageGuideSurfaceSection({ detail }: PluginSurfaceSectionProps) {
  const guides = detail.message_guides;
  const definitions = detail.message_definitions;
  const count = guides.length + definitions.length;
  return (
    <SurfaceSection
      count={count === 0 ? null : count}
      icon={<Compass aria-hidden="true" size={16} />}
      surface="message_guide"
    >
      {count === 0 ? <SurfaceUnavailable surface="message_guide" /> : null}
      {guides.map((guide) => (
        <CapabilityFact
          key={`${guide.target}:${guide.contributor_id}`}
          name={<code>{guide.target}</code>}
          value={
            <>
              <span>
                {t(
                  guide.runs
                    ? "plugins.detail.messageGuideTrigger"
                    : "plugins.detail.messageGuideNeverRuns",
                  { target: guide.target },
                )}
              </span>
              <span>{guide.injection_rule}</span>
              <Text role="supporting" className="plugin-capability-note">
                {t("plugins.detail.messageGuideContributor", {
                  contributor: guide.contributor_id,
                })}
              </Text>
            </>
          }
        />
      ))}
      {definitions.length === 0 ? null : (
        <CapabilitySubsection label={t("plugins.detail.sectionMessageDefinitions")}>
          <CapabilityRowList>
            {definitions.map((definition) => {
              // A definition with no top-level fields and no referenced type
              // has nothing a disclosure could open onto.
              const hasBody =
                definition.top_level_fields.length > 0 ||
                definition.nested_models.length > 0;
              return (
                <CapabilityRow
                  body={
                    hasBody ? (
                      <>
                        <PayloadFieldRows fields={definition.top_level_fields} />
                        {/* The types this payload references arrived with this
                            response. Each renders as its name, and what it declares
                            is read out of that map only once the name is opened —
                            no second request, and no recursive inflation of the
                            response. A model declares fields and an enum declares
                            members; a field naming a type nothing can look up
                            discloses nothing at all. */}
                        {definition.nested_models.length === 0 ? null : (
                          <CapabilitySubsection label={t("plugins.detail.sectionNestedModels")}>
                            <CapabilityRowList>
                              {definition.nested_models.map((model) => (
                                <CapabilityRow
                                  body={
                                    model.values.length > 0 || model.fields.length > 0
                                      ? <PayloadModelBody model={model} />
                                      : undefined
                                  }
                                  description=""
                                  key={model.name}
                                  name={model.name}
                                />
                              ))}
                            </CapabilityRowList>
                          </CapabilitySubsection>
                        )}
                      </>
                    ) : undefined
                  }
                  description={payloadFieldNames(definition)}
                  key={definition.name}
                  name={definition.name}
                  trailing={
                    <Text role="supporting" className="plugin-capability-note">
                      {t("plugins.detail.schemaVersion", {
                        version: String(definition.schema_version),
                      })}
                    </Text>
                  }
                />
              );
            })}
          </CapabilityRowList>
        </CapabilitySubsection>
      )}
    </SurfaceSection>
  );
}
