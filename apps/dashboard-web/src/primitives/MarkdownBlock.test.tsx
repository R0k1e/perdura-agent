// @vitest-environment jsdom

import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, describe, expect, it } from "vitest";
import { MarkdownBlock } from "@/primitives/MarkdownBlock";

let root: Root | null = null;
let container: HTMLDivElement | null = null;

async function render(text: string): Promise<HTMLDivElement> {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  container = document.createElement("div");
  document.body.append(container);
  root = createRoot(container);
  await act(async () => {
    root?.render(<MarkdownBlock text={text} />);
  });
  return container;
}

async function renderWithSourceToggle(text: string): Promise<HTMLDivElement> {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  container = document.createElement("div");
  document.body.append(container);
  root = createRoot(container);
  await act(async () => {
    root?.render(<MarkdownBlock sourceToggle text={text} />);
  });
  return container;
}

async function renderSourceOnly(text: string, alsoPassSourceToggle = false): Promise<HTMLDivElement> {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  container = document.createElement("div");
  document.body.append(container);
  root = createRoot(container);
  await act(async () => {
    root?.render(
      <MarkdownBlock sourceOnly sourceToggle={alsoPassSourceToggle} text={text} />,
    );
  });
  return container;
}

function sourceToggleButton(node: HTMLDivElement): HTMLButtonElement | null {
  return node.querySelector(".markdown-block-source-toggle");
}

async function click(button: HTMLButtonElement): Promise<void> {
  await act(async () => {
    button.dispatchEvent(new MouseEvent("click", { bubbles: true }));
  });
}

afterEach(async () => {
  await act(async () => root?.unmount());
  container?.remove();
  root = null;
  container = null;
});

// The real llm_wiki Skill entrypoint, whose front matter restates the manifest's
// own name and description — so rendering it is both wrong and redundant.
const SKILL_WITH_FRONT_MATTER = [
  "---",
  "name: llm-wiki",
  'description: "Explain how to use the LLM-Wiki system."',
  "---",
  "",
  "# Memory Handbook",
  "",
  "Use the memory tool for durable insights.",
].join("\n");

describe("MarkdownBlock", () => {
  it("does not render YAML front matter as prose", async () => {
    const node = await render(SKILL_WITH_FRONT_MATTER);

    // CommonMark alone reads the closing --- as a setext underline and promotes
    // the whole block to a heading, which is how a Skill's metadata ended up
    // rendered larger than its actual title.
    expect(node.textContent).not.toContain("name: llm-wiki");
    expect(node.textContent).not.toContain("description:");
    expect([...node.querySelectorAll("h1, h2, h3")].map((el) => el.textContent)).toEqual([
      "Memory Handbook",
    ]);
  });

  it("renders the document body after front matter normally", async () => {
    const node = await render(SKILL_WITH_FRONT_MATTER);

    expect(node.querySelector("h1")?.textContent).toBe("Memory Handbook");
    expect(node.textContent).toContain("Use the memory tool for durable insights.");
  });

  it("leaves a document without front matter unchanged", async () => {
    const node = await render("# Title\n\nBody text.\n");

    expect(node.querySelector("h1")?.textContent).toBe("Title");
    expect(node.textContent).toContain("Body text.");
  });

  it("still renders a thematic break that is not front matter", async () => {
    const node = await render("Intro paragraph.\n\n---\n\nAfter the rule.\n");

    expect(node.querySelector("hr")).not.toBeNull();
    expect(node.textContent).toContain("Intro paragraph.");
    expect(node.textContent).toContain("After the rule.");
  });

  // Markdown syntax and a fenced code sample, so the assertion below cannot
  // pass by coincidence: the rendered view must strip the syntax, and the
  // source view must not.
  const SOURCE_SAMPLE =
    "# Heading\n\n**bold** and _em_\n\n```python\nprint('hi')\n```\n\ntrailing line";

  it("renders no rendered/source control when the toggle is not enabled", async () => {
    const node = await render(SOURCE_SAMPLE);

    expect(sourceToggleButton(node)).toBeNull();
    expect(node.querySelector(".code-block-pre")?.textContent).toBe("print('hi')\n");
    expect(node.querySelector(".code-block-wrap")).not.toBeNull();
  });

  it("switches a toggled block to source text identical to what was given it", async () => {
    const node = await renderWithSourceToggle(SOURCE_SAMPLE);

    // Rendered by default: the fence became an <h1>, not literal "# Heading".
    expect(node.querySelector("h1")?.textContent).toBe("Heading");
    expect(node.textContent).not.toContain("# Heading");

    const toggle = sourceToggleButton(node);
    if (toggle === null) {
      throw new Error("Expected a rendered/source toggle control");
    }
    expect(toggle.getAttribute("aria-pressed")).toBe("false");

    await click(toggle);

    expect(toggle.getAttribute("aria-pressed")).toBe("true");
    expect(node.querySelector("h1")).toBeNull();
    // The exact string passed in, unprocessed — no heading promotion, no bold
    // markup stripped, no fence turned into a <pre><code> of only its body.
    expect(node.querySelector(".code-block-pre")?.textContent).toBe(SOURCE_SAMPLE);

    await click(toggle);

    expect(toggle.getAttribute("aria-pressed")).toBe("false");
    expect(node.querySelector("h1")?.textContent).toBe("Heading");
    expect(node.querySelector(".code-block-pre")?.textContent).toBe("print('hi')\n");
  });

  it("sourceOnly renders the exact source text with no toggle control at all", async () => {
    const node = await renderSourceOnly(SOURCE_SAMPLE);

    expect(sourceToggleButton(node)).toBeNull();
    expect(node.querySelector("h1")).toBeNull();
    expect(node.querySelector(".code-block-pre")?.textContent).toBe(SOURCE_SAMPLE);
  });

  it("sourceOnly wins over sourceToggle when both are given: still no toggle, still source", async () => {
    const node = await renderSourceOnly(SOURCE_SAMPLE, true);

    expect(sourceToggleButton(node)).toBeNull();
    expect(node.querySelector(".code-block-pre")?.textContent).toBe(SOURCE_SAMPLE);
  });

  // The defect this fixes: without remark-gfm, CommonMark does not recognize
  // pipe-table syntax at all, so the whole block renders as one literal-text
  // paragraph of pipe characters — an agent answering with a table showed the
  // reader raw pipes instead of rows and columns.
  it("renders a GFM pipe table as a real table, not literal pipe text", async () => {
    const node = await render(
      ["| Module | Status |", "| --- | --- |", "| loader | ready |"].join("\n"),
    );

    expect(node.textContent).not.toContain("|");
    const table = node.querySelector("table");
    expect(table).not.toBeNull();
    expect([...node.querySelectorAll("th")].map((el) => el.textContent)).toEqual([
      "Module",
      "Status",
    ]);
    expect([...node.querySelectorAll("td")].map((el) => el.textContent)).toEqual([
      "loader",
      "ready",
    ]);
  });

  it("renders a GFM pipe table the same way for a message as for a document", async () => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    container = document.createElement("div");
    document.body.append(container);
    root = createRoot(container);
    await act(async () => {
      root?.render(
        <MarkdownBlock
          authoring="message"
          text={["| Module | Status |", "| --- | --- |", "| loader | ready |"].join("\n")}
        />,
      );
    });

    expect(container.textContent).not.toContain("|");
    expect(container.querySelector("table")).not.toBeNull();
  });

  it("renders GFM strikethrough, task lists and bare-URL autolinks", async () => {
    const node = await render(
      ["~~deprecated~~", "", "- [x] done", "- [ ] pending", "", "https://example.com/path"].join(
        "\n",
      ),
    );

    expect(node.querySelector("del")?.textContent).toBe("deprecated");
    const checkboxes = [...node.querySelectorAll<HTMLInputElement>('input[type="checkbox"]')];
    expect(checkboxes.map((box) => box.checked)).toEqual([true, false]);
    expect(checkboxes.every((box) => box.disabled)).toBe(true);
    const autolink = node.querySelector("a");
    expect(autolink?.getAttribute("href")).toBe("https://example.com/path");
    expect(autolink?.textContent).toBe("https://example.com/path");
  });

  // Raw HTML stays off deliberately (see MarkdownBlock.tsx): a document
  // author's markup is untrusted input, and remark-gfm's extensions do not
  // parse or emit HTML, so adding it does not change this.
  it("still drops a raw HTML block rather than rendering it", async () => {
    const node = await render("<table><tr><td>raw</td></tr></table>");

    expect(node.querySelector("table")).toBeNull();
  });
});
