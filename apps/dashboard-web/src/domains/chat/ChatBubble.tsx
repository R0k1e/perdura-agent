import { Grid, Inline, Row, Stack, Text } from "@/primitives/StyleUtilities";
import type { ReactNode } from "react";
import { Button } from "@/primitives/Button";
import { hint, whenTruncated } from "@/primitives/tooltip";

function joinClasses(...values: Array<string | false | null | undefined>): string {
  return values.filter((value): value is string => typeof value === "string" && value !== "").join(" ");
}

export type ChatBubbleKind = "agent" | "user";

// Binds the accessible name to the handler, so an avatar cannot become operable
// without one: a control whose only content is two initials states nothing on its own.
export type ChatBubbleSenderAction = {
  label: string;
  onActivate: () => void;
};

export type ChatBubbleSenderIdentity = {
  avatarLabel: ReactNode;
  name: string;
  sourceLabel?: string | null;
  isOperator?: boolean;
  // Present when the avatar names something reachable; absent leaves it decorative.
  avatarAction?: ChatBubbleSenderAction;
};

// `named` when no written name accompanies the avatar: it then carries the name itself.
function SenderAvatar({ identity, named }: { identity: ChatBubbleSenderIdentity; named: boolean }) {
  const action = identity.avatarAction;
  if (action === undefined) {
    return (
      <span
        aria-hidden={named ? undefined : "true"}
        aria-label={named ? identity.name : undefined}
        className="perdura-text-label perdura-text-semibold chat-bubble-avatar"
        role={named ? "img" : undefined}
        {...hint(named ? identity.name : undefined)}
      >
        {identity.avatarLabel}
      </span>
    );
  }
  return (
    <Button
      aria-label={action.label}
      className="perdura-text-label perdura-text-semibold chat-bubble-avatar"
      onClick={action.onActivate}
      {...hint(action.label)}
      variant="row"
    >
      {identity.avatarLabel}
    </Button>
  );
}

export function ChatBubble({
  attachments,
  bubbleClassName,
  children,
  footer,
  kind,
  pending = false,
  quote,
  rowClassName,
  senderIdentity,
}: {
  // Objects the Message carries, shown between its sender and its text as
  // themselves rather than inside the text bubble.
  attachments?: ReactNode;
  bubbleClassName?: string;
  // Null when the Message has no text: it then renders no bubble.
  children: ReactNode;
  footer?: ReactNode;
  kind: ChatBubbleKind;
  pending?: boolean;
  // What this Message answers, stated above its own body the way a chat client
  // states it. Absent when the Message answers nothing.
  quote?: ReactNode;
  rowClassName?: string;
  senderIdentity?: ChatBubbleSenderIdentity;
}) {
  // The person reading is named by their avatar alone; writing "You" beside an
  // avatar that already says it states one speaker twice.
  const namedAbove = senderIdentity !== undefined && senderIdentity.isOperator !== true;
  return (
    <Row gap="tight"
      className={joinClasses("chat-bubble-row", `chat-bubble-row--${kind}`, rowClassName)}
      data-chat-bubble-kind={kind}
      data-chat-bubble-pending={pending ? "true" : undefined}
    >
      {/* The avatar shares its row with the written name. Attachments, the
          quote, and the body follow below that name. An operator has no
          written name, so the avatar stays on the trailing side of the message. */}
      <Row align="start" gap="normal" className="chat-bubble-line" data-chat-sender-operator={senderIdentity?.isOperator ? "true" : undefined}>
        {senderIdentity ? <SenderAvatar identity={senderIdentity} named={!namedAbove} /> : null}
        <Stack gap="tight" className="chat-bubble-stack">
          {senderIdentity && namedAbove ? (
            <Row as="span" gap="tight" className="perdura-text-metadata perdura-text-semibold chat-bubble-sender" data-chat-sender-kind={kind}>
              <span className="chat-bubble-sender-name" {...whenTruncated()}>{senderIdentity.name}</span>
              {senderIdentity.sourceLabel ? (
                <Text role="metadata" weight="regular" className="chat-bubble-sender-source">{senderIdentity.sourceLabel}</Text>
              ) : null}
            </Row>
          ) : null}
          {attachments}
          {children === null && quote === undefined ? null : (
            <Grid columns="implicit" gap="tight" className={joinClasses("chat-bubble", bubbleClassName)}>
              {quote}
              {children}
            </Grid>
          )}
          {footer ? <Inline align="center" gap="tight" className="chat-bubble-footer">{footer}</Inline> : null}
        </Stack>
      </Row>
    </Row>
  );
}
