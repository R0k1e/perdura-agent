// @vitest-environment jsdom

import { renderToStaticMarkup } from "react-dom/server";
import { afterEach, describe, expect, it, vi } from "vitest";
import { ChannelMessageView } from "@/generated/ui/schemas";
import { getLocale, Locale, setLocale } from "@/infra/i18n/locale";
import { ChannelThread } from "./ChannelThread";
import { toChannelChatEvent } from "./channelChatViewModel";

vi.mock("@/app/providers", () => ({
  useAppServices: () => ({ api: { url: (path: string) => path } }),
}));

const interactionContext = { contextId: "personal", api: { rootUrl: () => "http://localhost", url: (path: string) => path, fetch: globalThis.fetch } };
const initialLocale = getLocale();

function agentMessage(contextId: string, messageId: string) {
  return ChannelMessageView.parse({
    channel: "channel-1",
    message_id: messageId,
    meta: {
      name: "communication.message_posted",
      origin: null,
      sender_endpoint_id: `context:${contextId}`,
      sender_name: "Assistant",
      sender_is_user: false,
      sender_identity: {
        endpoint_id: `context:${contextId}`,
        endpoint_kind: "context",
        display_name: "Assistant",
        transport_label: null,
        avatar_label: "A",
        is_user: false,
        is_operator: false,
        context_id: contextId,
      },
    },
    data: { kind: "text", text: "Done." },
    attachments: [],
    inference_inbox_deliveries: [],
    created_at: 1_717_000_000,
  });
}

function renderedAvatars(): Element[] {
  const options = { apiRootUrl: "http://localhost", target: { connectionId: "local", contextId: "personal", inferenceId: null }, personalContextId: "personal" };
  const events = [agentMessage("personal", "from-personal"), agentMessage("workspace", "from-workspace")].map((message) => toChannelChatEvent(message, options));
  const container = document.createElement("div");
  container.innerHTML = renderToStaticMarkup(<ChannelThread events={events} interactionContext={interactionContext} />);
  return [...container.querySelectorAll(".chat-bubble-avatar")];
}

afterEach(() => setLocale(initialLocale));

describe("sender avatar", () => {
  it.each([Locale.EN, Locale.ZH_CN])("marks the Personal Agent with the product mark and a workspace Agent with its letter in %s", (locale) => {
    setLocale(locale);

    const [personal, workspace] = renderedAvatars();

    expect(personal?.querySelector("[data-brand-mark]")).not.toBeNull();
    expect(personal?.textContent?.trim()).toHaveLength(1);
    expect(workspace?.querySelector("[data-brand-mark]")).toBeNull();
    expect(workspace?.textContent).not.toBe("");
  });
});
