// @vitest-environment jsdom

import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { SearchField } from "./SearchField";

declare global {
  var IS_REACT_ACT_ENVIRONMENT: boolean | undefined;
}

let container: HTMLDivElement;
let root: Root;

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

function input(): HTMLInputElement {
  const node = container.querySelector("input");
  if (node === null) {
    throw new Error("SearchField did not render an input");
  }
  return node;
}

function pressEnter(target: Element): void {
  act(() => {
    target.dispatchEvent(
      new KeyboardEvent("keydown", { bubbles: true, cancelable: true, key: "Enter" }),
    );
  });
}

describe("SearchField", () => {
  // A caller that has not opted into onClear/onSubmit gets exactly the field
  // it asked for — no clear button materializes on its own, so the four
  // existing SearchField callers this task did not touch keep rendering
  // unchanged until they adopt the new props themselves.
  it("renders no clear button when the caller has not opted in", () => {
    act(() => {
      root.render(
        <SearchField ariaLabel="Search" onChange={() => undefined} value="query" />,
      );
    });

    expect(container.querySelector(".search-field-clear")).toBeNull();
  });

  it("shows the clear button only once there is something to clear", () => {
    function Harness() {
      return (
        <SearchField
          ariaLabel="Search"
          clearAriaLabel="Clear search"
          onChange={() => undefined}
          onClear={() => undefined}
          value=""
        />
      );
    }
    act(() => {
      root.render(<Harness />);
    });
    expect(container.querySelector(".search-field-clear")).toBeNull();

    act(() => {
      root.render(
        <SearchField
          ariaLabel="Search"
          clearAriaLabel="Clear search"
          onChange={() => undefined}
          onClear={() => undefined}
          value="query"
        />,
      );
    });
    expect(container.querySelector(".search-field-clear")).not.toBeNull();
  });

  it("clears through the caller's onClear and returns focus to the input", () => {
    const onClear = vi.fn();
    act(() => {
      root.render(
        <SearchField
          ariaLabel="Search"
          clearAriaLabel="Clear search"
          onChange={() => undefined}
          onClear={onClear}
          value="query"
        />,
      );
    });

    const clearButton = container.querySelector<HTMLButtonElement>(".search-field-clear");
    if (clearButton === null) {
      throw new Error("Missing clear button");
    }
    expect(clearButton.getAttribute("aria-label")).toBe("Clear search");

    act(() => clearButton.dispatchEvent(new MouseEvent("click", { bubbles: true })));

    expect(onClear).toHaveBeenCalledTimes(1);
    expect(document.activeElement).toBe(input());
  });

  it("calls onSubmit on Enter, and stays a no-op without one", () => {
    const onSubmit = vi.fn();
    act(() => {
      root.render(
        <SearchField
          ariaLabel="Search"
          onChange={() => undefined}
          onSubmit={onSubmit}
          value="query"
        />,
      );
    });

    pressEnter(input());
    expect(onSubmit).toHaveBeenCalledTimes(1);

    // No crash, no call, when the caller never asked Enter to do anything.
    act(() => {
      root.render(<SearchField ariaLabel="Search" onChange={() => undefined} value="query" />);
    });
    pressEnter(input());
    expect(onSubmit).toHaveBeenCalledTimes(1);
  });

  it("still runs a caller's own onKeyDown alongside the Enter wiring", () => {
    const onKeyDown = vi.fn();
    const onSubmit = vi.fn();
    act(() => {
      root.render(
        <SearchField
          ariaLabel="Search"
          onChange={() => undefined}
          onKeyDown={onKeyDown}
          onSubmit={onSubmit}
          value="query"
        />,
      );
    });

    pressEnter(input());
    expect(onKeyDown).toHaveBeenCalledTimes(1);
    expect(onSubmit).toHaveBeenCalledTimes(1);
  });
});
