// @vitest-environment node
import { Cluster, Grid, Inline, Row, Stack, Text } from "@/primitives/StyleUtilities";
import { DisclosurePanel } from "@/primitives/DisclosurePanel";

import { type Page } from "playwright";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";
import { PermissionSubject } from "@/domains/workbench/PermissionSubject";
import { CodeBlock } from "@/primitives/CodeBlock";
import { MarkdownBlock } from "@/primitives/MarkdownBlock";
import { SplitSurface, SplitSurfacePane } from "@/primitives/SplitSurface";
import { useStyledPage } from "./testUtils";

// Containment contract for the document primitives (MarkdownBlock, CodeBlock)
// wherever a tree overlay hosts them.
//
// A rendered document is unbounded input: a skill's SKILL.md carries absolute
// module paths, registry URLs and wide tables that no author sized for the pane
// they land in. The pane is what owns the width, so the document must converge
// into it — the region that scrolls is never the page.
//
// Two independent conditions decide this, and only the rendered box model can
// see either one:
//
//  1. every ancestor between the scroll region and the document must be able to
//     shrink below its content, or the document is laid out at max-content and
//     the pane grows to match. `.tree-root` is a flex container that is itself a
//     grid item on this path, so its default `min-width: auto` floods the pane.
//  2. the document itself must offer break opportunities inside unbreakable
//     tokens, or a single path or URL still overhangs a correctly-sized box.
//
// The `<pre>` case pins the other edge of the same contract: a code block owns
// its own horizontal scroll and must keep it. "Nothing overflows" is not the
// goal — the goal is that overflow is absorbed by the box that declared it.
//
// Text-content assertions cannot see any of this, so the shipped stylesheet
// barrel is injected into the production markup chain and the browser is asked
// for the resulting geometry.

// Real shapes: the longest module path a Perdura skill document cites, and a
// release URL of the kind a skill's install section carries. Both are single
// unbreakable tokens, which is the condition the wrap strategy has to survive.
const LONG_MODULE_PATH =
  "packages/perdura/src/perdura/infra/runtime/execution/agent_projection_binding_resolver_factory.py";
const LONG_URL =
  "https://registry.example.com/api/v2/packages/perdura-plugin-something/versions/1.4.7/artifacts/download?checksum=sha256-1f3c9a";

// The document shapes a skill file preview can render. `.md` renders through
// MarkdownBlock; every other extension renders through CodeBlock. Each entry is
// the primitive's own markup, so a rule that only holds for one primitive is
// caught by the other.
interface PreviewCase {
  readonly name: string;
  readonly markup: string;
  // Selector for the element that is allowed to scroll itself, if any.
  readonly selfScrolling?: string;
}

// `.markdown-block` (the wrapper) and, where the case content is itself
// Markdown, the whole subtree are rendered through the real MarkdownBlock
// primitive (src/primitives/MarkdownBlock.tsx) rather than hand-typed: the
// wrapper class and every content element MarkdownBlock emits are the
// primitive's own to compute, not this test's.
function markdownCaseMarkup(text: string): string {
  return renderToStaticMarkup(createElement(MarkdownBlock, { text }));
}

const MARKDOWN_CASES: readonly PreviewCase[] = [
  {
    name: "inline code carrying a module path",
    markup: markdownCaseMarkup(`Defined in \`${LONG_MODULE_PATH}\` and resolved at boot.`),
  },
  {
    name: "fenced block carrying a path and a URL",
    markup: markdownCaseMarkup("```\n" + `${LONG_MODULE_PATH} ${LONG_URL}` + "\n```"),
    selfScrolling: ".markdown-block pre",
  },
  {
    // A real GFM pipe table, rendered through the real MarkdownBlock. Its
    // pipeline (remark-parse + remark-frontmatter + remark-gfm +
    // remark-rehype, verified against src/primitives/MarkdownBlock.tsx) now
    // recognizes pipe-table syntax — CommonMark alone does not — and
    // produces a genuine `<table><thead>...<tbody>...` tree, so this case no
    // longer needs a hand-typed structural stand-in.
    name: "table wider than the pane",
    markup: markdownCaseMarkup(
      ["| Module | Artifact |", "| --- | --- |", `| ${LONG_MODULE_PATH} | ${LONG_URL} |`].join(
        "\n",
      ),
    ),
  },
  {
    name: "heading carrying a module path",
    markup: markdownCaseMarkup(`## ${LONG_MODULE_PATH}`),
  },
  {
    name: "paragraph carrying a bare URL",
    // remark-gfm autolinks a bare URL into an `<a>` — inheriting the same
    // `overflow-wrap: anywhere` as the rest of `.markdown-block`, so the
    // link text still has to converge into the pane on its own.
    markup: markdownCaseMarkup(LONG_URL),
  },
];

const CODE_BLOCK_CASE: PreviewCase = {
  name: "non-markdown file rendered as a code block",
  // `.code-block`, the `.code-block-copy` Button (`btn btn--row`), and
  // `.code-block-pre` are all CodeBlock's own composition
  // (src/primitives/CodeBlock.tsx) — rendered through the real primitive for
  // the same reason as the MarkdownBlock cases above.
  markup: renderToStaticMarkup(
    createElement(CodeBlock, { code: `${LONG_MODULE_PATH} = load("${LONG_URL}")` }),
  ),
  selfScrolling: ".code-block-pre",
};

const PREVIEW_CASES: readonly PreviewCase[] = [...MARKDOWN_CASES, CODE_BLOCK_CASE];

// The production chain from the scrolling region down to the preview, class for
// class: PluginsRouteView → PluginDetailPane → PluginDetailSection →
// PluginCapabilitiesSection → DisclosureTree → DisclosureTreeNode overlay.
function fixture(preview: string): string {
  return `
    ${renderToStaticMarkup(createElement(Grid<"main">, { columns: "implicit", as: "main", className: "plugins-shell", dangerouslySetInnerHTML: { __html: `
      <div class="rail-detail-surface plugin-rail-detail">
        <div class="rail-detail-pane rail-detail-pane--rail plugin-catalog-pane"></div>
        <div class="rail-detail-pane rail-detail-pane--detail plugin-detail-region">
          <article class="plugin-detail-pane">
            ${renderToStaticMarkup(createElement(Grid<"section">, { columns: "implicit", gap: "normal", as: "section", className: "plugin-detail-section plugin-capabilities", dangerouslySetInnerHTML: { __html: `
              ${renderToStaticMarkup(createElement(Grid, { columns: "single", gap: "loose", dangerouslySetInnerHTML: { __html: `
                <section class="plugin-capability-section" id="plugin-surface-skill">
                  <div class="plugin-capability-section-body">
                    ${renderToStaticMarkup(createElement(Grid, { columns: "single", gap: "0", as: "ul", className: "plugin-capability-item-list", dangerouslySetInnerHTML: { __html: `
                      <li class="plugin-capability-item">${renderToStaticMarkup(createElement(DisclosurePanel, { defaultOpen: true, summaryClassName: "plugin-capability-item-summary", summary: "FIXTURE_SUMMARY", children: "FIXTURE_BODY" })).replace("FIXTURE_SUMMARY", () => `
                          ${renderToStaticMarkup(createElement(Cluster, { wrap: "nowrap", align: "baseline", gap: "normal", as: "span", className: "plugin-capability-item-name", dangerouslySetInnerHTML: { __html: `<code>research</code>` } }))}
                          ${renderToStaticMarkup(createElement(Text, { role: "supporting", className: "plugin-capability-item-description", dangerouslySetInnerHTML: { __html: `Skill files.` } }))}
                        `).replace("FIXTURE_BODY", () => `
                        ${renderToStaticMarkup(createElement(Grid, { columns: "single", gap: "normal", className: "plugin-capability-item-body-content", dangerouslySetInnerHTML: { __html: `
                            <ul class="tree-root plugin-skill-file-tree" role="tree">
                              <li class="tree-node tree-node--leaf" data-depth="0" data-kind="leaf" role="treeitem" style="--tree-depth:0">
                                <div class="tree-node-row-shell">
                                  <button class="tree-node-row" data-row-surface="shared" type="button">
                                    <span class="tree-node-leading"></span>
                                    ${renderToStaticMarkup(createElement(Inline<"span">, { align: "center", gap: "tight", as: "span", className: "tree-node-body", dangerouslySetInnerHTML: { __html: `
                                      <span class="tree-node-marker"></span>
                                      <span class="tree-node-label"><code>SKILL.md</code></span>
                                      <span class="tree-node-trailing">${renderToStaticMarkup(createElement(Text, { role: "metadata", className: "plugin-skill-file-size", dangerouslySetInnerHTML: { __html: `2.1 kB` } }))}</span>
                                    ` } }))}
                                  </button>
                                </div>
                                <div class="plugin-skill-file-preview">${preview}</div>
                              </li>
                            </ul>
                        ` } }))}
                      `)}</li>
                    ` } }))}
                  </div>
                </section>
              ` } }))}
            ` } }))}
          </article>
        </div>
      </div>
    ` } }))}
  `;
}

interface Containment {
  readonly regionClientWidth: number;
  readonly regionScrollWidth: number;
  readonly previewClientWidth: number;
  readonly previewScrollWidth: number;
  readonly selfScrollingClientWidth: number | null;
  readonly selfScrollingScrollWidth: number | null;
  readonly selfScrollingOverflowX: string | null;
}

async function measure(page: Page, previewCase: PreviewCase): Promise<Containment> {
  return page.evaluate((selfScrolling: string | undefined) => {
    const required = (selector: string): Element => {
      const element = document.querySelector(selector);
      if (element === null) {
        throw new Error(`Skill preview fixture is missing ${selector}`);
      }
      return element;
    };
    const region = required(".plugin-detail-region");
    const preview = required(".plugin-skill-file-preview");
    const scroller = selfScrolling === undefined ? null : required(selfScrolling);
    return {
      regionClientWidth: region.clientWidth,
      regionScrollWidth: region.scrollWidth,
      previewClientWidth: preview.clientWidth,
      previewScrollWidth: preview.scrollWidth,
      selfScrollingClientWidth: scroller === null ? null : scroller.clientWidth,
      selfScrollingScrollWidth: scroller === null ? null : scroller.scrollWidth,
      selfScrollingOverflowX: scroller === null ? null : getComputedStyle(scroller).overflowX,
    };
  }, previewCase.selfScrolling);
}

// Wide enough for the two-pane layout, and narrow enough that a real document
// line cannot fit — the width at which the defect was reported.
const VIEWPORT_WIDTHS: readonly number[] = [1100, 1440];

describe("skill file preview containment", () => {
  const renderPage = useStyledPage();

  it.each(PREVIEW_CASES.map((previewCase) => [previewCase.name, previewCase] as const))(
    "keeps the detail region free of horizontal scroll: %s",
    async (_name, previewCase) => {
      for (const viewportWidth of VIEWPORT_WIDTHS) {
        const layout = await measure(
          await renderPage({
            markup: fixture(previewCase.markup),
            viewport: { height: 900, width: viewportWidth },
          }),
          previewCase,
        );
        expect(
          layout.regionScrollWidth,
          `viewport ${viewportWidth}px: region content ${layout.regionScrollWidth}px in ${layout.regionClientWidth}px box`,
        ).toBeLessThanOrEqual(layout.regionClientWidth + 1);
      }
    },
  );

  it.each(PREVIEW_CASES.map((previewCase) => [previewCase.name, previewCase] as const))(
    "keeps the preview inside the pane that owns the width: %s",
    async (_name, previewCase) => {
      for (const viewportWidth of VIEWPORT_WIDTHS) {
        const layout = await measure(
          await renderPage({
            markup: fixture(previewCase.markup),
            viewport: { height: 900, width: viewportWidth },
          }),
          previewCase,
        );
        expect(
          layout.previewScrollWidth,
          `viewport ${viewportWidth}px: preview content ${layout.previewScrollWidth}px in ${layout.previewClientWidth}px box`,
        ).toBeLessThanOrEqual(layout.previewClientWidth + 1);
        expect(
          layout.previewClientWidth,
          `viewport ${viewportWidth}px: preview box ${layout.previewClientWidth}px vs region ${layout.regionClientWidth}px`,
        ).toBeLessThanOrEqual(layout.regionClientWidth);
      }
    },
  );

  // The other edge of the contract: a code block absorbs its own overflow.
  // Wrapping it instead of scrolling it would destroy the line structure that
  // makes code readable, so the box must stay scrollable and its content must
  // stay wider than the box.
  it.each(
    PREVIEW_CASES.filter(
      (previewCase): previewCase is PreviewCase & { selfScrolling: string } =>
        previewCase.selfScrolling !== undefined,
    ).map((previewCase) => [previewCase.name, previewCase] as const),
  )("keeps the code block scrolling itself: %s", async (_name, previewCase) => {
    const layout = await measure(
      await renderPage({
        markup: fixture(previewCase.markup),
        viewport: { height: 900, width: 1100 },
      }),
      previewCase,
    );
    expect(layout.selfScrollingOverflowX).toBe("auto");
    expect(
      layout.selfScrollingScrollWidth,
      `code content ${String(layout.selfScrollingScrollWidth)}px in ${String(layout.selfScrollingClientWidth)}px box`,
    ).toBeGreaterThan((layout.selfScrollingClientWidth ?? 0) + 1);
  });
});

function chatSurface(content: string): string {
  const conversation = renderToStaticMarkup(createElement(SplitSurface, {
    ...{ "data-reply-layout": "closed" },
    className: "agent-chat-body",
    layout: "conversation",
    dangerouslySetInnerHTML: { __html: content },
  }));
  return `${renderToStaticMarkup(createElement(Row, { gap: "loose", className: "agent-chat-surface", dangerouslySetInnerHTML: { __html: `${conversation}` } }))}`;
}

// The same contract, at the narrowest host any document primitive has. A chat bubble
// is a fraction of a detail pane's width, and an Agent's message body is the same
// unbounded input a document is — module paths, release URLs, tables nobody sized for
// a bubble. The production chain, class for class: ChannelChatSurface's thread
// viewport → ChannelThread row → ChatBubble → MessageBody.
function chatFixture(preview: string): string {
  return chatSurface(`
    ${renderToStaticMarkup(createElement(Stack, { gap: "0", className: "agent-thread-viewport", dangerouslySetInnerHTML: { __html: `
      ${renderToStaticMarkup(createElement(Stack, { gap: "0", className: "agent-thread-content", dangerouslySetInnerHTML: { __html: `
        ${renderToStaticMarkup(createElement(Grid, { columns: "single", gap: "tight", className: "chat-thread-list", dangerouslySetInnerHTML: { __html: `
          ${renderToStaticMarkup(createElement(Grid, { columns: "single", gap: "0", className: "chat-thread-row", "data-chat-message-id": "msg-1", dangerouslySetInnerHTML: { __html: `
            ${renderToStaticMarkup(createElement(Row, { gap: "tight", className: "chat-bubble-row chat-bubble-row--agent", ...{"data-chat-bubble-kind": "agent"}, dangerouslySetInnerHTML: { __html: `
              ${renderToStaticMarkup(createElement(Row<"span">, { gap: "tight", as: "span", className: "perdura-text-metadata perdura-text-semibold chat-bubble-sender", ...{"data-chat-sender-kind": "agent"}, dangerouslySetInnerHTML: { __html: `
                <span class="chat-bubble-sender-name">Planner</span>
              ` } }))}
              ${renderToStaticMarkup(createElement(Row, { align: "start", gap: "normal", className: "chat-bubble-line", dangerouslySetInnerHTML: { __html: `
                <span class="chat-bubble-avatar">PL</span>
                ${renderToStaticMarkup(createElement(Stack, { gap: "tight", className: "chat-bubble-stack", dangerouslySetInnerHTML: { __html: `
                  ${renderToStaticMarkup(createElement(Grid, { columns: "implicit", gap: "tight", className: "chat-bubble", dangerouslySetInnerHTML: { __html: `
                    ${renderToStaticMarkup(createElement(Grid, { columns: "single", gap: "tight", className: "chat-message-copy", dangerouslySetInnerHTML: { __html: `${preview}` } }))}
                  ` } }))}
                ` } }))}
              ` } }))}
            ` } }))}
          ` } }))}
        ` } }))}
      ` } }))}
    ` } }))}
  `);
}

async function measureChat(page: Page, previewCase: PreviewCase): Promise<Containment> {
  return page.evaluate((selfScrolling: string | undefined) => {
    const required = (selector: string): Element => {
      const element = document.querySelector(selector);
      if (element === null) {
        throw new Error(`Chat bubble fixture is missing ${selector}`);
      }
      return element;
    };
    const region = required(".agent-thread-viewport");
    const preview = required(".chat-bubble");
    const scroller = selfScrolling === undefined ? null : required(selfScrolling);
    return {
      regionClientWidth: region.clientWidth,
      regionScrollWidth: region.scrollWidth,
      previewClientWidth: preview.clientWidth,
      previewScrollWidth: preview.scrollWidth,
      selfScrollingClientWidth: scroller === null ? null : scroller.clientWidth,
      selfScrollingScrollWidth: scroller === null ? null : scroller.scrollWidth,
      selfScrollingOverflowX: scroller === null ? null : getComputedStyle(scroller).overflowX,
    };
  }, previewCase.selfScrolling);
}

// A slide-over chat pane and a phone, not a document page.
const CHAT_VIEWPORT_WIDTHS: readonly number[] = [380, 640];

describe("agent message containment", () => {
  const renderPage = useStyledPage();

  it.each(MARKDOWN_CASES.map((previewCase) => [previewCase.name, previewCase] as const))(
    "keeps the thread free of horizontal scroll: %s",
    async (_name, previewCase) => {
      for (const viewportWidth of CHAT_VIEWPORT_WIDTHS) {
        const layout = await measureChat(
          await renderPage({
            markup: chatFixture(previewCase.markup),
            viewport: { height: 900, width: viewportWidth },
          }),
          previewCase,
        );
        expect(
          layout.regionScrollWidth,
          `viewport ${viewportWidth}px: thread content ${layout.regionScrollWidth}px in ${layout.regionClientWidth}px box`,
        ).toBeLessThanOrEqual(layout.regionClientWidth + 1);
      }
    },
  );

  it.each(MARKDOWN_CASES.map((previewCase) => [previewCase.name, previewCase] as const))(
    "keeps the body inside the bubble that owns the width: %s",
    async (_name, previewCase) => {
      for (const viewportWidth of CHAT_VIEWPORT_WIDTHS) {
        const layout = await measureChat(
          await renderPage({
            markup: chatFixture(previewCase.markup),
            viewport: { height: 900, width: viewportWidth },
          }),
          previewCase,
        );
        expect(
          layout.previewScrollWidth,
          `viewport ${viewportWidth}px: body ${layout.previewScrollWidth}px in ${layout.previewClientWidth}px bubble`,
        ).toBeLessThanOrEqual(layout.previewClientWidth + 1);
      }
    },
  );

  it("keeps a fenced block scrolling itself inside the bubble", async () => {
    const previewCase = MARKDOWN_CASES.find(
      (candidate): candidate is PreviewCase & { selfScrolling: string } =>
        candidate.selfScrolling !== undefined,
    );
    if (previewCase === undefined) {
      throw new Error("No self-scrolling Markdown case is declared");
    }
    const layout = await measureChat(
      await renderPage({
        markup: chatFixture(previewCase.markup),
        viewport: { height: 900, width: 380 },
      }),
      previewCase,
    );
    expect(layout.selfScrollingOverflowX).toBe("auto");
    expect(
      layout.selfScrollingScrollWidth,
      `code content ${String(layout.selfScrollingScrollWidth)}px in ${String(layout.selfScrollingClientWidth)}px box`,
    ).toBeGreaterThan((layout.selfScrollingClientWidth ?? 0) + 1);
  });
});

// The same contract on a Settings row. Remote access reports what the host's
// own Tailscale said, and a host's output is unbounded input the same way a
// document is: one unbroken line of diagnostic text no author sized for the row
// it lands in. The row declares its width (`width: min(100%, 760px)`), so the
// output has to converge into it — and it must keep scrolling itself, because a
// reader matches this text character by character against what Tailscale shows
// them and wrapping destroys that.
//
// The block already declared `overflow: auto` and still overhung the row: a
// block box in normal flow contributes its content's min-content width to the
// auto grid track above it whatever its own overflow says, so the track could
// not shrink and the panel grew past the row that owns the width.
const HOST_OUTPUT =
  "getting serve config: Failed to connect to local Tailscale daemon for /localapi/v0/serve-config; systemd unit tailscaled.service not running";
const SETUP_COMMAND =
  "sudo tailscale set --operator=$USER && sudo tailscale up --ssh --accept-routes";

// The production chain, class for class, from the top of the route: Settings is
// a top-level centre page, so `SettingsRouteView` wraps its own content in
// `DocumentCenterSurface` → `CenterSurfaceLayout`, and the stage and frame those
// add are what decide the width everything below converges into. A fixture that
// starts at `.settings-shell` measures a narrower page than the reader has and
// leaves the frame's own rules over this chain unexercised.
// SettingsRouteView → CenterSurfaceLayout → settings panel → SettingsSectionFrame
// → SettingsGroup → SettingsRow → DashboardAccessGroup.
function accessRowFixture(): string {
  return `
    <div>
     <div>
    ${renderToStaticMarkup(createElement(Grid, { columns: "single", as: "main", className: "settings-shell", dangerouslySetInnerHTML: { __html: `
      ${renderToStaticMarkup(createElement(SplitSurface, { className: "settings-layout", ...{ "data-phone-view": "detail" } },
        createElement(SplitSurfacePane, { as: "aside", className: "settings-rail", kind: "rail", label: "Settings sections" }),
        createElement(SplitSurfacePane, {
          as: "section", className: "settings-panel", kind: "detail",
          dangerouslySetInnerHTML: { __html: `
         <section aria-labelledby="settings-tab-general" id="settings-tabpanel" role="tabpanel" tabindex="-1">
          <section class="pane-section settings-section">
            <div class="settings-section-body">
              <div class="settings-row-stack">
                <section class="settings-group">
                  <div class="settings-group-head"><div class="settings-group-head-copy"><h2>Connection</h2></div></div>
                  ${renderToStaticMarkup(createElement(Grid, { columns: "implicit", gap: "tight", className: "settings-group-body", dangerouslySetInnerHTML: { __html: `
                    <div class="setting-row">
                      <div class="setting-row-label"><strong>Access</strong></div>
                      <div class="setting-control">
                        ${renderToStaticMarkup(createElement(Grid, { columns: "implicit", gap: "tight", className: "connection-next-step", dangerouslySetInnerHTML: { __html: `
                          ${renderToStaticMarkup(createElement(Grid, { columns: "implicit", gap: "tight", className: "failure-note", dangerouslySetInnerHTML: { __html: `<p class="failure-note__statement">Access-from-anywhere status could not be read.</p>` } }))}
                              <div class="readonly-text-panel">
                                <button class="btn btn--row readonly-text-panel-copy" type="button"></button>
                                <pre class="settings-json-block">${HOST_OUTPUT}</pre>
                              </div>
                          ${renderToStaticMarkup(createElement(Text<"p">, { role: "prose", tone: "secondary", as: "p", className: "settings-inline-note", dangerouslySetInnerHTML: { __html: `<code class="settings-setup-command">${SETUP_COMMAND}</code>` } }))}
                        ` } }))}
                      </div>
                    </div>
                  ` } }))}
                </section>
              </div>
            </div>
          </section>
         </section>
        ` },
        }),
      ))}
    ` } }))}
     </div>
    </div>
  `;
}

interface RowContainment {
  readonly rowClientWidth: number;
  readonly rowScrollWidth: number;
  readonly panelClientWidth: number;
  readonly panelScrollWidth: number;
  readonly outputRight: number;
  readonly rowRight: number;
  readonly preClientWidth: number;
  readonly preScrollWidth: number;
  readonly preOverflowX: string;
  readonly commandRight: number;
  readonly commandOverflowX: string;
}

async function measureAccessRow(page: Page): Promise<RowContainment> {
  return page.evaluate(() => {
    const required = (selector: string): Element => {
      const element = document.querySelector(selector);
      if (element === null) {
        throw new Error(`Access row fixture is missing ${selector}`);
      }
      return element;
    };
    const row = required(".connection-next-step");
    const panel = required(".settings-panel");
    const output = required(".readonly-text-panel");
    const pre = required(".settings-json-block");
    const command = required(".settings-setup-command");
    return {
      rowClientWidth: row.clientWidth,
      rowScrollWidth: row.scrollWidth,
      panelClientWidth: panel.clientWidth,
      panelScrollWidth: panel.scrollWidth,
      outputRight: Math.round(output.getBoundingClientRect().right),
      rowRight: Math.round(row.getBoundingClientRect().right),
      preClientWidth: pre.clientWidth,
      preScrollWidth: pre.scrollWidth,
      preOverflowX: getComputedStyle(pre).overflowX,
      commandRight: Math.round(command.getBoundingClientRect().right),
      commandOverflowX: getComputedStyle(command).overflowX,
    };
  });
}

// The widths the Settings surface is read at, including the one the defect was
// reported at.
const SETTINGS_VIEWPORT_WIDTHS: readonly number[] = [1100, 1440, 1728];

describe("settings access row containment", () => {
  const renderPage = useStyledPage();

  it("keeps the host's output inside the row that owns the width", async () => {
    for (const viewportWidth of SETTINGS_VIEWPORT_WIDTHS) {
      const layout = await measureAccessRow(
        await renderPage({
          markup: accessRowFixture(),
          viewport: { height: 900, width: viewportWidth },
        }),
      );
      expect(
        layout.outputRight,
        `viewport ${viewportWidth}px: host output ends at ${layout.outputRight}px, row ends at ${layout.rowRight}px`,
      ).toBeLessThanOrEqual(layout.rowRight);
      expect(
        layout.rowScrollWidth,
        `viewport ${viewportWidth}px: row content ${layout.rowScrollWidth}px in ${layout.rowClientWidth}px box`,
      ).toBeLessThanOrEqual(layout.rowClientWidth + 1);
      expect(
        layout.panelScrollWidth,
        `viewport ${viewportWidth}px: panel content ${layout.panelScrollWidth}px in ${layout.panelClientWidth}px box`,
      ).toBeLessThanOrEqual(layout.panelClientWidth + 1);
    }
  });

  it("keeps the host's output scrolling itself", async () => {
    const layout = await measureAccessRow(
      await renderPage({
        markup: accessRowFixture(),
        viewport: { height: 900, width: 1100 },
      }),
    );
    expect(layout.preOverflowX).toBe("auto");
    expect(
      layout.preScrollWidth,
      `host output ${layout.preScrollWidth}px in ${layout.preClientWidth}px box`,
    ).toBeGreaterThan(layout.preClientWidth + 1);
  });

  it("keeps a command that must not wrap scrolling itself", async () => {
    for (const viewportWidth of SETTINGS_VIEWPORT_WIDTHS) {
      const layout = await measureAccessRow(
        await renderPage({
          markup: accessRowFixture(),
          viewport: { height: 900, width: viewportWidth },
        }),
      );
      expect(layout.commandOverflowX).toBe("auto");
      expect(
        layout.commandRight,
        `viewport ${viewportWidth}px: command ends at ${layout.commandRight}px, row ends at ${layout.rowRight}px`,
      ).toBeLessThanOrEqual(layout.rowRight);
    }
  });
});

const LONG_PERMISSION_DIGEST =
  "e4014668e4014668e4014668e4014668e4014668e4014668e4014668e4014668";

function permissionSubjectFixture(): string {
  const subject = renderToStaticMarkup(createElement(PermissionSubject, {
    subject: {
      object: { kind: "plugin_catalog", instance_id: "instance", catalog_identity: LONG_PERMISSION_DIGEST },
      level: "read_write",
    },
  }));
  return chatSurface(`
    ${renderToStaticMarkup(createElement(Stack, { gap: "0", className: "agent-thread-viewport", dangerouslySetInnerHTML: { __html: `
      ${renderToStaticMarkup(createElement(Stack, { gap: "0", className: "agent-thread-content", dangerouslySetInnerHTML: { __html: `
      ${renderToStaticMarkup(createElement(Grid, { columns: "single", gap: "tight", className: "chat-thread-list", dangerouslySetInnerHTML: { __html: `
        ${renderToStaticMarkup(createElement(Grid, { columns: "single", gap: "0", className: "chat-thread-row", dangerouslySetInnerHTML: { __html: `
          ${renderToStaticMarkup(createElement(Row, { gap: "tight", className: "chat-bubble-row chat-bubble-row--agent", dangerouslySetInnerHTML: { __html: `
            ${renderToStaticMarkup(createElement(Grid, { columns: "implicit", gap: "tight", className: "chat-bubble chat-bubble--interaction", dangerouslySetInnerHTML: { __html: `
              ${renderToStaticMarkup(createElement(Grid, { columns: "single", className: "chat-bubble-interaction", dangerouslySetInnerHTML: { __html: `
                ${renderToStaticMarkup(createElement(Grid, { columns: "single", className: "agent-ask-status", dangerouslySetInnerHTML: { __html: `
                  ${renderToStaticMarkup(createElement(Grid, { columns: "single", gap: "normal", className: "agent-ask-permission", dangerouslySetInnerHTML: { __html: `
                    ${renderToStaticMarkup(createElement(Grid, { columns: "implicit", gap: "tight", className: "approval-scope", dangerouslySetInnerHTML: { __html: `${subject}` } }))}
                  ` } }))}
                ` } }))}
              ` } }))}
            ` } }))}
          ` } }))}
        ` } }))}
      ` } }))}
      ` } }))}
    ` } }))}
  `);
}

interface PermissionSubjectContainment {
  readonly threadClientWidth: number;
  readonly threadScrollWidth: number;
  readonly bubbleClientWidth: number;
  readonly bubbleScrollWidth: number;
  readonly bubbleMaxWidth: string;
  readonly chatContainerType: string;
  readonly subjectClientWidth: number;
  readonly codeRight: number;
  readonly bubbleRight: number;
  readonly selectorWhiteSpace: string;
  readonly selectorText: string;
}

async function measurePermissionSubject(
  page: Page,
): Promise<PermissionSubjectContainment> {
  return page.evaluate(() => {
    const required = <T extends Element>(selector: string): T => {
      const element = document.querySelector<T>(selector);
      if (element === null) {
        throw new Error(`Permission subject fixture is missing ${selector}`);
      }
      return element;
    };
    const thread = required<HTMLElement>(".agent-thread-viewport");
    const bubble = required<HTMLElement>(".chat-bubble--interaction");
    const subject = required<HTMLElement>(".access-subject-object");
    const code = required<HTMLElement>(".access-subject-object > .access-path");
    return {
      threadClientWidth: thread.clientWidth,
      threadScrollWidth: thread.scrollWidth,
      bubbleClientWidth: bubble.clientWidth,
      bubbleScrollWidth: bubble.scrollWidth,
      bubbleMaxWidth: getComputedStyle(bubble).maxWidth,
      chatContainerType: getComputedStyle(
        required<HTMLElement>(".agent-chat-surface"),
      ).containerType,
      subjectClientWidth: subject.getBoundingClientRect().width,
      codeRight: code.getBoundingClientRect().right,
      bubbleRight: bubble.getBoundingClientRect().right,
      selectorWhiteSpace: getComputedStyle(code).whiteSpace,
      selectorText: code.textContent ?? "",
    };
  });
}

describe("permission subject containment", () => {
  const renderPage = useStyledPage();

  it("wraps a full digest inside a narrow interaction card", async () => {
    const layout = await measurePermissionSubject(
      await renderPage({
        markup: permissionSubjectFixture(),
        viewport: { height: 900, width: 380 },
      }),
    );

    expect(layout.selectorWhiteSpace).toBe("normal");
    expect(layout.selectorText).toBe(LONG_PERMISSION_DIGEST);
    expect(layout.bubbleMaxWidth).toBe("640px");
    expect(layout.chatContainerType).toBe("inline-size");
    expect(layout.codeRight).toBeLessThanOrEqual(layout.bubbleRight);
    expect(layout.bubbleScrollWidth).toBeLessThanOrEqual(
      layout.bubbleClientWidth + 1,
    );
    expect(layout.threadScrollWidth).toBeLessThanOrEqual(
      layout.threadClientWidth + 1,
    );
    expect(layout.subjectClientWidth).toBeLessThanOrEqual(layout.bubbleClientWidth);
  });
});

describe("Markdown reading measure", () => {
  const renderPage = useStyledPage();

  it.each(["file-preview-document", "personal-submission-detail"])(
    "aligns prose, tables, and code inside %s",
    async (surface) => {
      const markdown = renderToStaticMarkup(createElement(MarkdownBlock, {
        text: "A paragraph.\n\n| A | B |\n| --- | --- |\n| Left | Right |\n\n```text\n" + LONG_MODULE_PATH + "\n```",
      }));
      for (const width of [1440, 390]) {
        const page = await renderPage({ markup: `<main class="${surface}">${markdown}</main>`, viewport: { width, height: 900 } });
        const bounds = await page.locator(".markdown-block > :is(p, .markdown-table, .code-block, pre)").evaluateAll(
          (blocks) => blocks.map((block) => {
            const { left, right } = block.getBoundingClientRect();
            return { left, right };
          }),
        );
        expect(bounds).toHaveLength(3);
        expect(bounds).toEqual(Array.from({ length: 3 }, () => bounds[0]));
        expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(width);
      }
    },
  );
});
