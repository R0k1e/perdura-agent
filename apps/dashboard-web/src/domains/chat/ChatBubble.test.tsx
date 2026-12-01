// @vitest-environment jsdom

import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";
import { ChatBubble } from "./ChatBubble";

function rendered(markup: string): HTMLElement {
  const container = document.createElement("div");
  container.innerHTML = markup;
  return container;
}

describe("ChatBubble", () => {
  it("places an agent avatar beside the sender name and the body below that name", () => {
    const container = rendered(renderToStaticMarkup(
      <ChatBubble
        attachments={<span className="chat-attachment-list">notes.txt</span>}
        footer={<small>Jun 23, 10:00</small>}
        kind="agent"
        pending
        quote={<span className="chat-reply-quote">Earlier</span>}
        senderIdentity={{
          avatarLabel: "PL",
          name: "Planner",
          sourceLabel: "Task",
        }}
      >
        <strong>Planner replied.</strong>
      </ChatBubble>,
    ));
    const line = container.querySelector(".chat-bubble-line");
    const name = line?.querySelector(".chat-bubble-sender-name");
    const body = line?.querySelector(".chat-bubble");
    const text = container.textContent ?? "";

    expect(container.querySelector(".chat-bubble-row")?.getAttribute("data-chat-bubble-kind")).toBe("agent");
    expect(container.querySelector(".chat-bubble-row > .chat-bubble-sender")).toBeNull();
    expect(line?.querySelector(".chat-bubble-avatar")).not.toBeNull();
    expect(name?.textContent).toBe("Planner");
    expect(line?.querySelector(".chat-bubble-sender-source")?.textContent).toBe("Task");
    expect(name !== null && name !== undefined && body !== null && body !== undefined && (name.compareDocumentPosition(body) & Node.DOCUMENT_POSITION_FOLLOWING)).toBeTruthy();
    expect(text.indexOf("Planner")).toBeLessThan(text.indexOf("notes.txt"));
    expect(text.indexOf("notes.txt")).toBeLessThan(text.indexOf("Earlier"));
    expect(text.indexOf("Earlier")).toBeLessThan(text.indexOf("Planner replied."));
    expect(container.innerHTML).not.toContain("chat-bubble-sender-dot");
  });

  it("keeps a named user message end-aligned with the avatar beside the name", () => {
    const container = rendered(renderToStaticMarkup(
      <ChatBubble
        kind="user"
        senderIdentity={{
          avatarLabel: "Y",
          name: "You",
          sourceLabel: "Feishu",
        }}
      >
        <strong>Need an update.</strong>
      </ChatBubble>,
    ));
    const line = container.querySelector(".chat-bubble-row--user .chat-bubble-line");
    const name = line?.querySelector(".chat-bubble-sender-name");
    const body = line?.querySelector(".chat-bubble");

    expect(line?.querySelector(".chat-bubble-avatar")).not.toBeNull();
    expect(name?.textContent).toBe("You");
    expect(line?.querySelector(".chat-bubble-sender-source")?.textContent).toBe("Feishu");
    expect(name !== null && name !== undefined && body !== null && body !== undefined && (name.compareDocumentPosition(body) & Node.DOCUMENT_POSITION_FOLLOWING)).toBeTruthy();
  });

  it("names an operator from the trailing avatar without a second written name", () => {
    const container = rendered(renderToStaticMarkup(
      <ChatBubble
        kind="user"
        senderIdentity={{
          avatarLabel: "Y",
          isOperator: true,
          name: "You",
        }}
      >
        <strong>Need an update.</strong>
      </ChatBubble>,
    ));

    expect(container.querySelector(".chat-bubble-row--user")).not.toBeNull();
    expect(container.querySelector(".chat-bubble-sender-name")).toBeNull();
    expect(container.querySelector('[data-chat-sender-operator="true"] .chat-bubble-avatar')?.getAttribute("aria-label")).toBe("You");
  });
});
