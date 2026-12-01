// @vitest-environment jsdom

import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { NoticeStoreProvider, useNoticeStore } from "@/app/noticeStore";
import { NoticeOverlay } from "./NoticeOverlay";

function PushNotice() {
  const { pushNotice } = useNoticeStore();
  return (
    <button onClick={() => pushNotice("Build failed", "error")} type="button">
      Push
    </button>
  );
}

describe("NoticeOverlay", () => {
  beforeEach(() => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  });

  afterEach(() => {
    document.body.innerHTML = "";
    vi.restoreAllMocks();
  });

  it("renders and dismisses notices through the notice surface", async () => {
    vi.spyOn(window, "setTimeout").mockImplementation(() => 0 as never);
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);

    await act(async () => {
      root.render(
        <NoticeStoreProvider>
          <PushNotice />
          <NoticeOverlay />
        </NoticeStoreProvider>,
      );
    });

    const pushButton = container.querySelector("button");
    expect(pushButton).not.toBeNull();
    await act(async () => {
      pushButton?.dispatchEvent(new MouseEvent("click", { bubbles: true }));
    });

    const tray = container.querySelector(".perdura-notice-tray");
    const notice = container.querySelector(".perdura-notice");
    const bubble = container.querySelector(".perdura-notice__bubble");

    expect(tray).not.toBeNull();
    expect(notice).not.toBeNull();
    expect(bubble).not.toBeNull();
    expect(tray?.contains(notice ?? null)).toBe(true);
    expect(notice?.contains(bubble ?? null)).toBe(true);
    expect(bubble?.parentElement).toBe(notice);
    expect(notice?.classList.contains("is-error")).toBe(true);
    // The tray is shell furniture. Borrowing the chat bubble put the notice's
    // surface under a stylesheet loaded later, which then decided what it
    // looked like — so the notice carries no chat class at all.
    expect(notice?.className).not.toContain("chat-bubble");
    expect(bubble?.className).not.toContain("chat-bubble");
    expect(bubble?.classList.contains("perdura-notice__bubble")).toBe(true);
    expect(container.textContent).toContain("Build failed");

    const dismissButton = container.querySelector(".perdura-notice-dismiss");
    expect(dismissButton).not.toBeNull();
    await act(async () => {
      dismissButton?.dispatchEvent(new MouseEvent("click", { bubbles: true }));
    });
    expect(container.querySelector(".perdura-notice")).toBeNull();

    await act(async () => {
      root.unmount();
    });
  });
});
