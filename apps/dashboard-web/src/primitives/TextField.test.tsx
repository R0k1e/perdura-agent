// @vitest-environment jsdom

import { act } from "react";
import type { ReactElement } from "react";
import { createRoot } from "react-dom/client";
import type { Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { TextField } from "./TextField";

declare global {
  var IS_REACT_ACT_ENVIRONMENT: boolean | undefined;
}

function typeInto(target: HTMLInputElement | HTMLTextAreaElement, value: string) {
  const prototype = target instanceof HTMLTextAreaElement ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
  const valueSetter = Object.getOwnPropertyDescriptor(prototype, "value")?.set;
  if (valueSetter === undefined) {
    throw new Error("value setter is unavailable.");
  }
  valueSetter.call(target, value);
  target.dispatchEvent(new Event("input", { bubbles: true }));
}

function keydown(target: Element, key: string) {
  target.dispatchEvent(new KeyboardEvent("keydown", { key, bubbles: true, cancelable: true }));
}

function renderInto(element: ReactElement): { container: HTMLDivElement; root: Root } {
  const container = document.createElement("div");
  document.body.appendChild(container);
  const root = createRoot(container);
  act(() => {
    root.render(element);
  });
  return { container, root };
}

describe("TextField", () => {
  beforeEach(() => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  });

  afterEach(() => {
    document.body.innerHTML = "";
  });

  it("reports every keystroke through onChange", () => {
    const onChange = vi.fn();
    const { container } = renderInto(<TextField ariaLabel="Channel name" onChange={onChange} value="" />);
    const input = container.querySelector("input");
    if (!(input instanceof HTMLInputElement)) {
      throw new Error("TextField did not render an input.");
    }
    act(() => typeInto(input, "growth-team"));
    expect(onChange).toHaveBeenCalledExactlyOnceWith("growth-team");
  });

  it("calls onSubmit with the current value on Enter", () => {
    const onSubmit = vi.fn();
    const { container } = renderInto(
      <TextField ariaLabel="Job goal" onChange={vi.fn()} onSubmit={onSubmit} value="ship it" />,
    );
    const input = container.querySelector("input");
    if (!(input instanceof HTMLInputElement)) {
      throw new Error("TextField did not render an input.");
    }
    act(() => keydown(input, "Enter"));
    expect(onSubmit).toHaveBeenCalledExactlyOnceWith("ship it");
  });

  it("supports multiline with a live character counter", () => {
    const onChange = vi.fn();
    const { container } = renderInto(
      <TextField ariaLabel="Description" maxLength={20} multiline onChange={onChange} value="hello" />,
    );
    const textarea = container.querySelector("textarea");
    if (!(textarea instanceof HTMLTextAreaElement)) {
      throw new Error("TextField did not render a textarea for multiline.");
    }
    expect(container.querySelector(".text-field__counter")?.textContent).toBe("5/20");
    act(() => keydown(textarea, "Enter"));
    // Enter must insert a newline in a textarea, never submit.
    expect(onChange).not.toHaveBeenCalled();
  });
});
