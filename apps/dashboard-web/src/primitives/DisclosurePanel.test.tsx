// @vitest-environment jsdom

import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it } from "vitest";
import { DisclosurePanel } from "./DisclosurePanel";

let container: HTMLDivElement;
let root: ReturnType<typeof createRoot>;

beforeEach(() => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  container = document.createElement("div");
  document.body.appendChild(container);
  root = createRoot(container);
});

afterEach(() => {
  act(() => root.unmount());
  container.remove();
});

describe("DisclosurePanel", () => {
  it("renders a caret and a native toggle by default", () => {
    act(() => {
      root.render(
        <DisclosurePanel summary="Section title">
          <p>Body</p>
        </DisclosurePanel>,
      );
    });

    expect(container.querySelector("details")).not.toBeNull();
    expect(container.querySelector(".perdura-disclosure-caret")).not.toBeNull();
    expect(container.textContent).toBe("Section titleBody");
  });

  it("renders no caret and no <details> toggle when caret is false, showing the body unconditionally", () => {
    act(() => {
      root.render(
        <DisclosurePanel caret={false} summary="Nothing to open">
          <p>Static body</p>
        </DisclosurePanel>,
      );
    });

    expect(container.querySelector("details")).toBeNull();
    expect(container.querySelector(".perdura-disclosure-caret")).toBeNull();
    expect(container.textContent).toBe("Nothing to openStatic body");
  });

  it("keeps the summary row at the same viewport offset when collapsing shrinks the scroll container", async () => {
    const scrollRootRef: { current: HTMLDivElement | null } = { current: null };
    act(() => {
      root.render(
        <div
          ref={(node) => {
            scrollRootRef.current = node;
          }}
          style={{ overflowY: "auto" }}
        >
          <DisclosurePanel defaultOpen summary="Row the reader is looking at">
            <p>A body long enough that closing it shrinks the scroll container.</p>
          </DisclosurePanel>
        </div>,
      );
    });
    const scrollRoot = scrollRootRef.current;
    const summary = container.querySelector("summary");
    const details = container.querySelector("details");
    if (scrollRoot === null || summary === null || details === null) {
      throw new Error("Fixture did not render a scroll root, a summary and a details element");
    }

    // A scroll container whose content currently overflows it, so a shrink
    // from collapsing this panel is what would otherwise clamp its scrollTop
    // and bounce the row the reader is looking at.
    Object.defineProperty(scrollRoot, "scrollHeight", { configurable: true, value: 1000 });
    Object.defineProperty(scrollRoot, "clientHeight", { configurable: true, value: 400 });
    scrollRoot.scrollTop = 500;

    // The summary's own viewport offset before the toggle (captured on
    // click) and after the browser clamped the scroll container's position
    // in response to the body collapsing (read when `toggle` fires) — jsdom
    // performs no layout, so the two reads are stubbed directly.
    let rectCall = 0;
    const tops = [200, 50];
    Object.defineProperty(summary, "getBoundingClientRect", {
      configurable: true,
      value: () => {
        const top = tops[Math.min(rectCall, tops.length - 1)];
        rectCall += 1;
        return { top, bottom: top, left: 0, right: 0, width: 0, height: 0, x: 0, y: top, toJSON() {} };
      },
    });

    // Captures the anchor: fires before the native default action, exactly
    // like a real click on the summary would.
    act(() => {
      summary.dispatchEvent(new MouseEvent("click", { bubbles: true, cancelable: true }));
    });
    // jsdom does not implement the browser's own click-toggles-<details>
    // activation behaviour, so the collapse this panel would perform as the
    // click's default action is driven here instead — the same state change
    // a real browser makes, landing on the same `toggle` handler this panel
    // registers via `onToggle`. jsdom queues the resulting `toggle` event via
    // `setTimeout`, so the flip and the awaited flush stand in for it.
    (details as HTMLDetailsElement).open = false;
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 0));
    });

    // The summary moved from viewport offset 200 to 50 (a delta of -150) as
    // a side effect of the collapse; the panel must claw exactly that back
    // out of the scroll container so the row does not appear to jump.
    expect(scrollRoot.scrollTop).toBe(500 - 150);
  });
});
