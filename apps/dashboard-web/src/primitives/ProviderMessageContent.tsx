import { Fragment, type ReactNode } from "react";

/**
 * The two shapes `AgentProviderMessage.content` (and its Dashboard Full
 * Context projection `DashboardProviderMessageView.content`) may take: plain
 * text for every text-only Step, or an ordered block tuple — a leading
 * `{"type": "text", ...}` block followed by `media_ref` blocks — collapsed
 * exactly the way `build_message_content` collapses it server-side. Every
 * surface that reads this projection shares this one reading rather than
 * each re-interpreting the union on its own.
 */
export type ProviderMessageContent = string | Record<string, unknown>[];
export type ProviderMessageBlock = Record<string, unknown>;

export function providerMessageBlockField(
  block: ProviderMessageBlock,
  key: string,
): string {
  const value = block[key];
  return typeof value === "string" ? value : "";
}

// Media never precedes text: a text block is always the leading block when
// one is present, so the character count states the recorded text alone —
// it must never claim to size the media bytes actually sent to the provider.
// Counted by Unicode code point, not UTF-16 code unit: an astral character
// such as an emoji is one character to a reader and must not be reported as
// the two surrogates that happen to encode it.
export function providerMessageCharacterCount(content: ProviderMessageContent): number {
  if (typeof content === "string") {
    return Array.from(content).length;
  }
  return content.reduce(
    (total, block) =>
      providerMessageBlockField(block, "type") === "text"
        ? total + Array.from(providerMessageBlockField(block, "text")).length
        : total,
    0,
  );
}

export function providerMessageMediaBlockCount(content: ProviderMessageContent): number {
  if (typeof content === "string") {
    return 0;
  }
  return content.filter((block) => providerMessageBlockField(block, "type") !== "text")
    .length;
}

/**
 * Render one message's exact recorded content. Plain text renders verbatim —
 * byte-identical to every text-only Step's rendering. A media-bearing
 * block-tuple content renders each recorded block in place: its text block
 * as text, each non-text block through the caller's own `renderMediaBlock`.
 * A block is never re-stringified as flattened JSON (Required enforcement:
 * Full Context must never render a media block as flattened JSON text, and
 * must never silently omit a recorded, non-empty media tuple).
 */
export function ProviderMessageContentView({
  content,
  className,
  renderMediaBlock,
}: {
  content: ProviderMessageContent;
  /** Applied to the leading text `<pre>` alone, so a text-only message keeps
   * the exact single-element structure every caller styled before media
   * support existed. */
  className?: string;
  renderMediaBlock: (block: ProviderMessageBlock, index: number) => ReactNode;
}): ReactNode {
  if (typeof content === "string") {
    // Only a message that carries or answers a call can be empty: an
    // assistant call with no text beside it, or a Step that observed nothing.
    return content === "" ? null : <pre className={className}>{content}</pre>;
  }
  return (
    <>
      {content.map((block, index) =>
        providerMessageBlockField(block, "type") === "text" ? (
          <pre className={className} key={index}>
            {providerMessageBlockField(block, "text")}
          </pre>
        ) : (
          renderMediaBlock(block, index)
        ),
      )}
    </>
  );
}

/** One call an assistant message replayed (`DashboardReplayedCallView`). */
export type ProviderMessageCall = {
  call_id: string;
  name: string;
  code: string;
};

/**
 * Render the calls one assistant message replayed: the caller's own label
 * line for each, then its code verbatim as code. A replayed call is part of
 * what the Provider received, so a Full Context surface shows it beside the
 * message text rather than omitting it.
 */
export function ProviderMessageCallsView({
  calls,
  className,
  renderLabel,
}: {
  calls: readonly ProviderMessageCall[];
  /** Applied to each call's code `<pre>`, like the message text's. */
  className?: string;
  renderLabel: (call: ProviderMessageCall) => ReactNode;
}): ReactNode {
  return (
    <>
      {calls.map((call) => (
        <Fragment key={call.call_id}>
          {renderLabel(call)}
          <pre className={className}>
            <code>{call.code}</code>
          </pre>
        </Fragment>
      ))}
    </>
  );
}
