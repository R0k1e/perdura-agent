// @vitest-environment jsdom

import { act, useRef } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { AnchoredPopover } from "./AnchoredPopover";

declare global {
  var IS_REACT_ACT_ENVIRONMENT: boolean | undefined;
}

// floating-ui observes element size to keep the surface placed; jsdom lacks
// ResizeObserver, so it is stubbed for these placement-agnostic behaviour tests.
class TestResizeObserver implements ResizeObserver {
  observe() {}
  unobserve() {}
  disconnect() {}
}

function Harness({ open, onDismiss, onSurfaceEnter, onSurfaceLeave }: { open: boolean; onDismiss: () => void; onSurfaceEnter?: () => void; onSurfaceLeave?: () => void }) {
  const anchorRef = useRef<HTMLButtonElement>(null);
  return (
    <div>
      <button ref={anchorRef} type="button">
        anchor
      </button>
      <AnchoredPopover onPointerEnter={onSurfaceEnter} onPointerLeave={onSurfaceLeave} anchorRef={anchorRef} onDismiss={onDismiss} open={open} role="listbox">
        <button role="option" type="button">
          Option A
        </button>
      </AnchoredPopover>
    </div>
  );
}

describe("AnchoredPopover", () => {
  let container: HTMLDivElement;
  let root: ReturnType<typeof createRoot>;

  beforeEach(() => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    globalThis.ResizeObserver = TestResizeObserver;
    container = document.createElement("div");
    document.body.appendChild(container);
    root = createRoot(container);
  });

  afterEach(() => {
    act(() => root.unmount());
    container.remove();
    document.body.innerHTML = "";
  });

  function render(open: boolean, onDismiss: () => void) {
    act(() => {
      root.render(<Harness onDismiss={onDismiss} open={open} />);
    });
  }

  it("renders nothing while closed", () => {
    render(false, vi.fn());
    expect(document.querySelector('[role="listbox"]')).toBeNull();
  });

  it("portals its children out of the anchor's container when open", () => {
    render(true, vi.fn());
    const listbox = document.querySelector('[role="listbox"]');
    expect(listbox).not.toBeNull();
    expect(container.contains(listbox)).toBe(false);
    expect(document.body.textContent).toContain("Option A");
  });

  it("unmounts its open surface when the consumer closes it", () => {
    render(true, vi.fn());
    expect(document.querySelector('[role="option"]')).not.toBeNull();
    render(false, vi.fn());
    expect(document.querySelector('[role="option"]')).toBeNull();
  });

  it("lets consumers handle entry and exit on the whole surfaced area", () => {
    const entered = vi.fn(); const left = vi.fn();
    act(() => root.render(<Harness open onDismiss={vi.fn()} onSurfaceEnter={entered} onSurfaceLeave={left} />));
    const surface = document.querySelector('[role="listbox"]')!;
    act(() => surface.dispatchEvent(new MouseEvent("pointerover", { bubbles: true })));
    act(() => surface.dispatchEvent(new MouseEvent("pointerout", { bubbles: true, relatedTarget: document.body })));
    expect(entered).toHaveBeenCalledTimes(1);
    expect(left).toHaveBeenCalledTimes(1);
  });

  it("calls onDismiss on Escape", () => {
    const onDismiss = vi.fn();
    render(true, onDismiss);
    act(() => {
      document.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true }));
    });
    expect(onDismiss).toHaveBeenCalledTimes(1);
  });
});
