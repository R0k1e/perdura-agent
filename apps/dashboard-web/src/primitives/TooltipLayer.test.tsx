// @vitest-environment jsdom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { beforeEach, describe, expect, it } from "vitest";
import { TooltipLayer } from "./TooltipLayer";

describe("TooltipLayer", () => {
  beforeEach(() => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    document.body.innerHTML = "";
  });

  it("renders one portal bubble for a hovered [data-tooltip] and clears it on leave", async () => {
    const anchor = document.createElement("button");
    anchor.setAttribute("data-tooltip", "Copy id");
    anchor.setAttribute("data-tooltip-side", "top");
    document.body.appendChild(anchor);

    const host = document.createElement("div");
    document.body.appendChild(host);
    const root = createRoot(host);
    await act(async () => {
      root.render(<TooltipLayer />);
    });

    // Nothing until hovered.
    expect(document.querySelector(".tooltip-layer")).toBeNull();

    await act(async () => {
      anchor.dispatchEvent(new Event("pointerover", { bubbles: true }));
    });
    const bubble = document.querySelector(".tooltip-layer");
    expect(bubble).not.toBeNull();
    expect(bubble?.textContent).toBe("Copy id");
    expect(bubble?.getAttribute("role")).toBe("tooltip");
    // Side class drives placement; a single authority renders the appearance.
    expect(bubble?.classList.contains("is-top")).toBe(true);

    await act(async () => {
      anchor.dispatchEvent(new Event("pointerout", { bubbles: true }));
    });
    expect(document.querySelector(".tooltip-layer")).toBeNull();

    await act(async () => {
      root.unmount();
    });
  });

  it("dismisses on Escape", async () => {
    const anchor = document.createElement("button");
    anchor.setAttribute("data-tooltip", "Rename");
    document.body.appendChild(anchor);
    const host = document.createElement("div");
    document.body.appendChild(host);
    const root = createRoot(host);
    await act(async () => {
      root.render(<TooltipLayer />);
    });

    await act(async () => {
      anchor.focus();
      anchor.dispatchEvent(new FocusEvent("focusin", { bubbles: true }));
    });
    expect(document.querySelector(".tooltip-layer")?.textContent).toBe("Rename");

    await act(async () => {
      document.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true }));
    });
    expect(document.querySelector(".tooltip-layer")).toBeNull();

    await act(async () => {
      root.unmount();
    });
  });

  it("does not outlive a press on its control or a focus the browser does not show", async () => {
    const trigger = document.createElement("button");
    trigger.setAttribute("data-tooltip", "Create work");
    const close = document.createElement("button");
    close.setAttribute("data-tooltip", "Close dialog");
    document.body.append(trigger, close);
    const host = document.createElement("div");
    document.body.appendChild(host);
    const root = createRoot(host);
    await act(async () => {
      root.render(<TooltipLayer />);
    });

    await act(async () => {
      trigger.dispatchEvent(new Event("pointerover", { bubbles: true }));
    });
    expect(document.querySelector(".tooltip-layer")?.textContent).toBe("Create work");
    await act(async () => {
      trigger.dispatchEvent(new Event("pointerdown", { bubbles: true }));
    });
    expect(document.querySelector(".tooltip-layer")).toBeNull();

    // A dialog moving focus without showing it, as after a click, adds no bubble.
    await act(async () => {
      close.dispatchEvent(new FocusEvent("focusin", { bubbles: true }));
    });
    expect(document.querySelector(".tooltip-layer")).toBeNull();

    await act(async () => {
      root.unmount();
    });
  });

  it("shows an element's own text only while it is clipped", async () => {
    const name = document.createElement("span");
    name.setAttribute("data-tooltip-truncated", "");
    name.style.overflowX = "hidden";
    name.textContent = "A very long workspace name";
    document.body.appendChild(name);
    const host = document.createElement("div");
    document.body.appendChild(host);
    const root = createRoot(host);
    await act(async () => {
      root.render(<TooltipLayer />);
    });
    const size = (scroll: number, client: number) => {
      Object.defineProperty(name, "scrollWidth", { configurable: true, value: scroll });
      Object.defineProperty(name, "clientWidth", { configurable: true, value: client });
    };

    size(100, 100);
    await act(async () => {
      name.dispatchEvent(new Event("pointerover", { bubbles: true }));
    });
    expect(document.querySelector(".tooltip-layer")).toBeNull();

    size(240, 100);
    await act(async () => {
      name.dispatchEvent(new Event("pointerover", { bubbles: true }));
    });
    expect(document.querySelector(".tooltip-layer")?.textContent).toBe("A very long workspace name");

    await act(async () => {
      root.unmount();
    });
  });
});
