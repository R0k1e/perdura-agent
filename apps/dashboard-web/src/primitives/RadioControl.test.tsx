// @vitest-environment jsdom

import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { RadioControl } from "./RadioControl";

describe("RadioControl", () => {
  beforeEach(() => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  });

  afterEach(() => {
    document.body.innerHTML = "";
  });

  it("preserves native radio behavior behind shared visual chrome", async () => {
    const onChange = vi.fn();
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);
    await act(async () => {
      root.render(
        <RadioControl aria-label="First" checked={false} name="group" onChange={onChange} value="a" />,
      );
    });

    const input = container.querySelector<HTMLInputElement>('input[type="radio"]');
    expect(input?.className).toBe("radio-control__input");
    expect(input?.name).toBe("group");
    expect(input?.value).toBe("a");
    expect(input?.checked).toBe(false);
    input?.focus();
    expect(document.activeElement).toBe(input);
    input?.click();
    expect(onChange).toHaveBeenCalledOnce();
    await act(async () => root.unmount());
  });

  it("groups by name into one exclusive choice", async () => {
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);
    await act(async () => {
      root.render(
        <form>
          <RadioControl aria-label="First" defaultChecked name="group" value="a" />
          <RadioControl aria-label="Second" name="group" value="b" />
        </form>,
      );
    });

    const radios = [...container.querySelectorAll<HTMLInputElement>('input[type="radio"]')];
    expect(radios).toHaveLength(2);
    expect(radios.filter((radio) => radio.checked).map((radio) => radio.value)).toEqual(["a"]);
    radios[1]?.click();
    expect(radios.filter((radio) => radio.checked).map((radio) => radio.value)).toEqual(["b"]);
    await act(async () => root.unmount());
  });

  it("owns the disabled state", async () => {
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);
    await act(async () => {
      root.render(<RadioControl aria-label="Blocked" disabled name="group" value="a" />);
    });

    const input = container.querySelector<HTMLInputElement>('input[type="radio"]');
    expect(input?.disabled).toBe(true);
    await act(async () => root.unmount());
  });
});
