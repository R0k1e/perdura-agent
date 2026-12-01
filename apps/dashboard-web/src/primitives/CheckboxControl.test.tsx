// @vitest-environment jsdom

import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { CheckboxControl } from "./CheckboxControl";

describe("CheckboxControl", () => {
  beforeEach(() => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  });

  afterEach(() => {
    document.body.innerHTML = "";
  });

  it("preserves native checkbox behavior behind shared visual chrome", async () => {
    const onChange = vi.fn();
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);
    await act(async () => {
      root.render(<label><CheckboxControl aria-label="Enabled" onChange={onChange} /></label>);
    });

    const input = container.querySelector<HTMLInputElement>('input[type="checkbox"]');
    expect(input?.className).toBe("checkbox-control__input");
    expect(input?.checked).toBe(false);
    input?.focus();
    expect(document.activeElement).toBe(input);
    input?.click();
    expect(input?.checked).toBe(true);
    expect(onChange).toHaveBeenCalledOnce();
    await act(async () => root.unmount());
  });

  it("owns the disabled state", async () => {
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);
    await act(async () => {
      root.render(<CheckboxControl aria-label="Locked" disabled />);
    });

    const input = container.querySelector<HTMLInputElement>('input[type="checkbox"]');
    expect(input?.disabled).toBe(true);
        await act(async () => root.unmount());
  });
});
