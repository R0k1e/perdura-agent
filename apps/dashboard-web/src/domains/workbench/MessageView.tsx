import { Cluster, Grid, Row, Text } from "@/primitives/StyleUtilities";
import type { AgentVisibleMessage } from "@/generated/ui/schemas";
import type { ReactNode } from "react";
import { DisclosurePanel } from "@/primitives/DisclosurePanel";
import { RecordedValue, recordedScalarText } from "@/primitives/RecordedValue";
import { t } from "@/infra/i18n/t";
import { hint } from "@/primitives/tooltip";

function senderLabel(message: AgentVisibleMessage): string {
  const source = message.meta.source;
  if ("endpoint_id" in source) {
    return source.endpoint_id;
  }
  return source.component_id;
}

function compactRecordedTime(displayAt: string): string {
  return /\b\d{2}:\d{2}:\d{2}\b/.exec(displayAt)?.[0] ?? displayAt;
}

/**
 * A one-line read of what a Message carries, derived from `data` for the closed
 * head.
 *
 * This is a display derivation and not a recorded field: no part of a Message
 * is a body, so nothing here may be read back as one. The Message keeps `data`
 * itself, and the opened Message renders it whole.
 *
 * The first top-level string is the closest a payload comes to prose. With no
 * string, the first top-level scalar states the single value the payload is
 * about. With neither, the key names say what the payload is made of. A payload
 * that carries nothing has no preview, so no empty line is drawn for it.
 */
function messageDataPreview(data: AgentVisibleMessage["data"]): string | null {
  const entries = Object.entries(data);
  if (entries.length === 0) {
    return null;
  }
  for (const [, value] of entries) {
    if (typeof value === "string" && value.trim() !== "") {
      return value;
    }
  }
  // A posted message carries its prose one level down, as `content.text`.
  for (const [, value] of entries) {
    if (value !== null && typeof value === "object" && "text" in value && typeof value.text === "string" && value.text.trim() !== "") {
      return value.text;
    }
  }
  for (const [, value] of entries) {
    if (value === null || typeof value === "object") {
      continue;
    }
    const text = recordedScalarText(value);
    if (text.trim() !== "") {
      return text;
    }
  }
  return entries.map(([name]) => name).join(", ");
}

// One of the four parts the Agent reads, under the Agent's own name for it.
function MessageField({ label, children }: { label: string; children: ReactNode }) {
  return (
    <Grid align="baseline" columns="implicit" gap="normal" className="step-message-field">
      <Text role="metadata" className="step-message-field-label">{label}</Text>
      <div className="step-message-field-body">{children}</div>
    </Grid>
  );
}

/**
 * One recorded Agent-visible Message, read as a Message: who sent it, what kind
 * it is, when it arrived, how many of its parts it carries, a one-line preview
 * of its payload, and — once opened — those parts in the order the Agent reads
 * them.
 *
 * `meta` is always one of them: a Message always carries its own id. The other
 * three are drawn only where the Message carries them, so an absent part is
 * absent rather than an empty row.
 */
export function MessageView({
  displayAt,
  id,
  message,
}: {
  displayAt: string;
  id?: string;
  message: AgentVisibleMessage;
}) {
  const meta = message.meta;
  const data = message.data;
  const guide = message.guide ?? [];
  const memory = message.memory ?? [];
  const preview = messageDataPreview(data);
  const carriesData = Object.keys(data).length > 0;
  const partCount =
    1 + [carriesData, guide.length > 0, memory.length > 0].filter(Boolean).length;
  return (
    <DisclosurePanel
      className="step-record-row step-message"
      id={id}
      summary={
        <>
          <Cluster as="span" wrap="nowrap" align="baseline" gap="tight" className="step-message-top">
            <Text role="label" weight="semibold" className="step-message-from">{senderLabel(message)}</Text>
            <Text role="metadata" className="step-message-role">{meta.name}</Text>
          </Cluster>
          <Cluster as="span" wrap="nowrap" align="baseline" gap="tight" className="step-message-top">
            <Text role="metadata" className="step-message-parts">
              {t("workbench.stepDetailInspector.messagePartsCountTemplate", {
                count: partCount,
              })}
            </Text>
            <Text as="time" role="metadata"
              className="step-message-time"
              dateTime={String(meta.at)}
              {...hint(String(meta.at))}
            >
              {compactRecordedTime(displayAt)}
            </Text>
          </Cluster>
          {preview === null ? null : (
            <Text role="supporting" className="step-message-preview">{preview}</Text>
          )}
        </>
      }
      summaryClassName="step-message-head"
    >
      <Grid columns="single" gap="normal" className="step-message-fields">
        <MessageField label={t("workbench.stepDetailInspector.messageMetaHeading")}>
          <RecordedValue value={meta} />
        </MessageField>
        {carriesData ? (
          <MessageField label={t("workbench.stepDetailInspector.messageDataHeading")}>
            <RecordedValue value={data} />
          </MessageField>
        ) : null}
        {guide.length === 0 ? null : (
          <MessageField label={t("workbench.stepDetailInspector.messageGuideHeading")}>
            <ol className="step-message-guide">
              {guide.map((line) => (
                <li key={line}>{line}</li>
              ))}
            </ol>
          </MessageField>
        )}
        {memory.length === 0 ? null : (
          <MessageField label={t("workbench.stepDetailInspector.messageMemoryHeading")}>
            <Grid columns="single" gap="normal" className="step-message-memory-list">
              {memory.map((hit) => {
                const tags = hit.tags ?? [];
                return (
                  <article key={hit.path}>
                    <Row gap="normal" className="step-message-memory-head">
                      <strong>{hit.title}</strong>
                      <code>{hit.score.toFixed(3)}</code>
                    </Row>
                    {/* Tags are the concept's classification, never part of its
                        text, so they sit above the excerpt as chips and nobody
                        reads them as prose. An untagged concept is untagged,
                        not an empty row. */}
                    {tags.length === 0 ? null : (
                      <Row gap="tight" className="step-message-memory-tags">
                        {tags.map((tag) => (
                          <span className="chip chip--soft" key={tag}>
                            {tag}
                          </span>
                        ))}
                      </Row>
                    )}
                    <p>{hit.excerpt}</p>
                  </article>
                );
              })}
            </Grid>
          </MessageField>
        )}
      </Grid>
    </DisclosurePanel>
  );
}
