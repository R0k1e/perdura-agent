// @vitest-environment jsdom

import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { useCopyToClipboard } from "./useCopyToClipboard";

const writeText = vi.fn(() => Promise.resolve());

function CopyHarness({ value }: { value: string }) {
  const { copied, copy } = useCopyToClipboard(50);
  return (
    <button onClick={() => copy(value)} type="button">
      {copied ? "Copied" : "Copy"}
    </button>
  );
}

describe("useCopyToClipboard", () => {
  beforeEach(() => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    writeText.mockClear();
    Object.defineProperty(navigator, "clipboard", {
      configurable: true,
      value: { writeText },
    });
  });

  afterEach(() => {
    vi.useRealTimers();
    document.body.innerHTML = "";
  });

  it("writes the value and reverts the copied state after the reset delay", async () => {
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);

    await act(async () => {
      root.render(<CopyHarness value="briefs/setup.md" />);
    });

    const button = container.querySelector("button");
    expect(button?.textContent).toBe("Copy");

    await act(async () => button?.click());
    expect(writeText).toHaveBeenCalledWith("briefs/setup.md");
    expect(button?.textContent).toBe("Copied");

    // Drive the reset delay on a fake clock so a loaded machine cannot reorder it.
    await act(async () => vi.advanceTimersByTime(49));
    expect(button?.textContent).toBe("Copied");
    await act(async () => vi.advanceTimersByTime(1));
    expect(button?.textContent).toBe("Copy");

    await act(async () => root.unmount());
  });

  it("does not write an empty value", async () => {
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);

    await act(async () => {
      root.render(<CopyHarness value="" />);
    });

    await act(async () => container.querySelector("button")?.click());
    expect(writeText).not.toHaveBeenCalled();
    expect(container.querySelector("button")?.textContent).toBe("Copy");

    await act(async () => root.unmount());
  });

  it("does not update state after the owning component unmounts", async () => {
    const errors: unknown[] = [];
    const consoleError = vi.spyOn(console, "error").mockImplementation((...args) => {
      errors.push(args);
    });
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);

    await act(async () => {
      root.render(<CopyHarness value="briefs/setup.md" />);
    });
    await act(async () => container.querySelector("button")?.click());
    await act(async () => root.unmount());
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 80));
    });

    expect(errors).toEqual([]);
    consoleError.mockRestore();
  });
});
