import type { ReactNode } from "react";
import { ProductMark } from "@/primitives/ProductMark";
import type { ChannelChatEventViewModel } from "./channelChatViewModel";

/**
 * What a sender's round avatar shows. The Personal Agent shows the product's
 * own mark; every other sender keeps the letters of its name.
 */
export function senderAvatar(
  event: Pick<ChannelChatEventViewModel, "senderAvatarLabel" | "senderIsPersonalAgent">,
): ReactNode | null {
  if (event.senderIsPersonalAgent === true) return <ProductMark />;
  return event.senderAvatarLabel ?? null;
}
