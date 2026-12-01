// @vitest-environment jsdom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { describe, expect, it, vi } from "vitest";
import { PersonalSearch } from "./PersonalSearch";

describe("Search public surface", () => {
  it("opens Search as an accessible modal with keyboard dismissal", async () => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    const container = document.createElement("div"); document.body.append(container);
    const root = createRoot(container); const close = vi.fn();
    await act(async () => root.render(<PersonalSearch query="" onSearch={vi.fn()} open onClose={close}><p>Results</p></PersonalSearch>));
    const dialog = document.querySelector('[role="dialog"]');
    expect(dialog?.getAttribute("aria-modal")).toBe("true");
    expect(dialog?.querySelector("input")).toBeInstanceOf(HTMLInputElement);
    expect(dialog?.querySelector('[aria-label="Close dialog"]')).toBeNull();
    expect(dialog?.querySelector(".search-field-clear")).toBeNull();
    const backdrop = dialog?.parentElement;
    await act(async () => backdrop?.dispatchEvent(new MouseEvent("click", { bubbles: true })));
    expect(close).toHaveBeenCalledOnce();
    close.mockClear();
    await act(async () => dialog?.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true })));
    expect(close).toHaveBeenCalledOnce();
    await act(async () => root.unmount()); container.remove();
  });
  it("keeps the unsent draft when the persistent search surface closes and reopens", async () => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    const container = document.createElement("div"); document.body.append(container); const root = createRoot(container);
    const render = (open: boolean) => <PersonalSearch query="" onSearch={vi.fn()} open={open} onClose={vi.fn()}><p>Results</p></PersonalSearch>;
    await act(async () => root.render(render(true)));
    const input = document.querySelector("input");
    if (!(input instanceof HTMLInputElement)) throw new Error("Search input did not render");
    await act(async () => { Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")?.set?.call(input, "unsent query"); input.dispatchEvent(new Event("input", { bubbles: true })); });
    await act(async () => root.render(render(false)));
    await act(async () => root.render(render(true)));
    expect(document.querySelector("input")?.value).toBe("unsent query");
    expect(document.querySelector(".search-field-clear")).toBeNull();
    expect(document.activeElement).toBe(document.querySelector("input"));
    await act(async () => root.unmount()); container.remove();
  });
});

it("uses the search input as its modal header and keeps results in their own region", async () => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  const container = document.createElement("div"); document.body.append(container); const root = createRoot(container);
  try {
    await act(async () => root.render(<PersonalSearch query="needle" onSearch={vi.fn()} open onClose={vi.fn()}><button>Exact result</button></PersonalSearch>));
    const dialog = document.querySelector('[role="dialog"]');
    expect(dialog?.querySelector(".dialog-head input")).toBeInstanceOf(HTMLInputElement);
    expect(dialog?.querySelector(".personal-search-results-region button")?.textContent).toBe("Exact result");
    expect(dialog?.getAttribute("aria-label")).toBe("Search");
    const input = dialog?.querySelector("input");
    await act(async () => input?.dispatchEvent(new KeyboardEvent("keydown", { key: "ArrowDown", bubbles: true })));
    expect(document.activeElement?.textContent).toBe("Exact result");
    await act(async () => document.activeElement?.dispatchEvent(new KeyboardEvent("keydown", { key: "ArrowUp", bubbles: true })));
    expect(document.activeElement).toBe(input);
  } finally { await act(async () => root.unmount()); container.remove(); }
});
