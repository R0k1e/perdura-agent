// @vitest-environment jsdom

import { act } from "react";
import type { ReactNode } from "react";
import { createRoot } from "react-dom/client";
import { describe, expect, it, vi } from "vitest";
import { CodeBlock } from "./CodeBlock";

declare global {
  var IS_REACT_ACT_ENVIRONMENT: boolean | undefined;
}

globalThis.IS_REACT_ACT_ENVIRONMENT = true;

async function render(node: ReactNode) {
  const container = document.createElement("div");
  document.body.appendChild(container);
  const root = createRoot(container);
  await act(async () => {
    root.render(node);
  });
  return { container, root };
}

describe("CodeBlock", () => {
  it("renders a known language with syntax highlighting", async () => {
    const source = "def add(a, b):\n    return a + b\n";
    const { container, root } = await render(<CodeBlock code={source} language="python" />);
    expect(container.querySelector(".code-block")).not.toBeNull();
    // Highlighting wraps tokens in hljs-* spans without altering the underlying text.
    expect(container.querySelector("[class*='hljs-']")).not.toBeNull();
    expect(container.querySelector(".code-block-pre")?.textContent).toBe(source);
    await act(async () => root.unmount());
  });

  it("renders an unknown language as plain text with no highlight markup", async () => {
    const source = "just some plain text";
    const { container, root } = await render(<CodeBlock code={source} />);
    expect(container.querySelector(".code-block")).not.toBeNull();
    expect(container.querySelector("[class*='hljs-']")).toBeNull();
    expect(container.querySelector(".code-block-pre")?.textContent).toBe(source);
    await act(async () => root.unmount());
  });

  it("preserves the exact source characters so a copy yields the raw source", async () => {
    const source = '{\n  "key": "value",\n  "n": 42\n}\n';
    const { container, root } = await render(<CodeBlock code={source} language="json" />);
    expect(container.querySelector(".code-block-pre")?.textContent).toBe(source);
    await act(async () => root.unmount());
  });

  it("exposes a copy affordance", async () => {
    const { container, root } = await render(<CodeBlock code={"x = 1"} language="python" />);
    expect(container.querySelector(".code-block-copy")).not.toBeNull();
    await act(async () => root.unmount());
  });

  it("folds an overflowing preview while preserving the source and wrap control", async () => {
    const source = "print('kept')\n".repeat(40);
    const height = vi.spyOn(HTMLElement.prototype, "clientHeight", "get").mockReturnValue(200);
    const scrollHeight = vi.spyOn(HTMLElement.prototype, "scrollHeight", "get").mockReturnValue(640);
    const { container, root } = await render(<CodeBlock code={source} foldLong wrapToggle />);
    try {
      const disclosure = container.querySelector<HTMLButtonElement>("button[aria-controls]");
      const block = container.querySelector(".code-block");
      expect(disclosure?.getAttribute("aria-expanded")).toBe("false");
      expect(block?.classList).toContain("is-folded");
      expect(container.querySelector(".code-block-wrap")).not.toBeNull();
      await act(async () => disclosure?.click());
      expect(disclosure?.getAttribute("aria-expanded")).toBe("true");
      expect(block?.classList).not.toContain("is-folded");
      expect(container.querySelector(".code-block-pre")?.textContent).toBe(source);
      await act(async () => disclosure?.click());
      expect(block?.classList).toContain("is-folded");
    } finally {
      await act(async () => root.unmount());
      height.mockRestore();
      scrollHeight.mockRestore();
    }
  });

  // A raise: the line that raised is marked, only lines that never started are
  // dimmed, and the raw source handed to copy is untouched by the marks.
  it("marks the raising line and every line below the executed boundary as unrun", async () => {
    const source = "a = 1\nb = 2\nraise RuntimeError('stop')\nc = 3\n";
    const { container, root } = await render(
      <CodeBlock code={source} executedLineCount={2} language="python" />,
    );
    expect(container.querySelector("[data-code-line='1']")?.classList).not.toContain(
      "is-raised",
    );
    expect(container.querySelector("[data-code-line='1']")?.classList).not.toContain(
      "is-unrun",
    );
    expect(container.querySelector("[data-code-line='2']")?.classList).not.toContain(
      "is-raised",
    );
    expect(container.querySelector("[data-code-line='3']")?.classList).toContain(
      "is-raised",
    );
    expect(container.querySelector("[data-code-line='4']")?.classList).toContain(
      "is-unrun",
    );
    await act(async () => root.unmount());
  });

  it("draws no boundary when the executed line count is null", async () => {
    const source = "a = 1\nb = 2\n";
    const { container, root } = await render(
      <CodeBlock code={source} executedLineCount={null} language="python" />,
    );
    expect(container.querySelector(".code-block-boundary")).toBeNull();
    expect(container.querySelector("[data-code-line='1']")).toBeNull();
    await act(async () => root.unmount());
  });
});
