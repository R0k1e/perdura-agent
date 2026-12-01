// @vitest-environment node
import { Cluster, Grid, Inline, Row, Text } from "@/primitives/StyleUtilities";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { DisclosurePanel } from "@/primitives/DisclosurePanel";

import { type Page } from "playwright";
import { describe, expect, it } from "vitest";
import { useStyledPage } from "@/styles/testUtils";

// The shipped defect was invisible to every existing test: they assert on
// `textContent`, which is identical whether a row reads cleanly or its name is
// printed on top of its description. Only real layout can see it, so this suite
// injects the real stylesheets into a fixture and measures the result.
// Real declarations, so the fixture fails for the same reasons the product does.
// Both are real declarations, copied from the product: `events` registers
// `list_subscriptions`, and `entry.edit` is the longest signature a builtin
// handle declares. A name that no builtin registers would measure a layout
// nothing can produce.
const LONGEST_TOOL_NAME = "events.list_subscriptions";
const LONGEST_METHOD_SIGNATURE =
  "await entry.edit(*, title: str | None = None, content: str | None = None," +
  " description: str | None = None, tags: list[str] | None = None," +
  " resource: str | None = None," +
  " status: 'draft' | 'stable' | 'deprecated' | None = None," +
  " stale_after: str | None = None) -> None";
// A real builtin tool description, and one of the longest any package ships.
// A collapsed row must stay one line however much of this it is handed: a
// paragraph per row turns a list of what a package offers into a wall to scroll.
const LONGEST_TOOL_DESCRIPTION =
  "Host-owned activation convergence: attach the first discovered session to"
  + " the current task and deliver the mandatory verification greeting. Returns"
  + " status='connected' only after the verification message is delivered;"
  + " status='waiting_for_first_message' when no session is discovered yet;"
  + " status='attached_verification_failed' with delivery evidence when attach"
  + " succeeds but the greeting is not delivered.";
const LONGEST_MESSAGE_NAME = "plugin.llm_wiki.tool_result";
// The widest name the catalog spells for a surface this region draws a section
// for. Configuration fields is wider still, but the configuration region owns
// that surface and this region never heads a section with it.
const LONGEST_SECTION_TITLE = "Filesystem plane";
// The longest projected value any fact row carries: a memory contribution's
// author-declared injection rule is a sentence, not a word.
const LONGEST_FACT_VALUE =
  "Injected into the memory_index Data Plane section of every assembled Step," +
  " recomputed once per Step assembly as a whole snapshot.";

const TOUCH_TARGET_MIN_PX = 44;

// Every grid row in the region, by the class the production markup uses.
const CONTENT_ROW_SELECTORS = [
  ".plugin-capability-section-head",
  ".plugin-capability-item-summary",
  ".plugin-capability-fact",
  ".plugin-capability-method-head",
];

// Every cell whose text must converge inside its own track.
const CELL_SELECTORS = [
  ".plugin-capability-section-title",
  ".plugin-capability-item-name > code",
  ".plugin-capability-item-description",
  ".plugin-capability-fact-name",
  ".plugin-capability-fact-value",
  ".plugin-capability-method-name",
  ".plugin-capability-method-description",
];

function harnessStyles(paneWidth: number): string {
  return `
    * { box-sizing: border-box; }
    html, body { margin: 0; }
    .harness { width: ${paneWidth}px; }
  `;
}

function fixture(): string {
  return `
    <div class="harness">
      <div class="plugin-detail-region">
        <article class="plugin-detail-pane">
          ${renderToStaticMarkup(createElement(Grid<"section">, { columns: "implicit", gap: "normal", as: "section", className: "plugin-detail-section", dangerouslySetInnerHTML: { __html: `
            ${renderToStaticMarkup(createElement(Grid, { columns: "single", gap: "0", className: "plugin-capabilities-content", dangerouslySetInnerHTML: { __html: `
              <section class="plugin-capability-section" id="plugin-surface-tool">
                ${renderToStaticMarkup(createElement(Grid<"header">, { columns: "implicit", gap: "loose", as: "header", className: "plugin-capability-section-head", dangerouslySetInnerHTML: { __html: `
                  ${renderToStaticMarkup(createElement(Row<"h4">, { align: "center", gap: "normal", as: "h4", className: "plugin-capability-section-title", dangerouslySetInnerHTML: { __html: `<svg width="16" height="16"></svg>Tools` } }))}
                  ${renderToStaticMarkup(createElement(Text, { role: "metadata", className: "plugin-capability-count", dangerouslySetInnerHTML: { __html: `5` } }))}
                ` } }))}
                <div class="plugin-capability-section-body">
                  ${renderToStaticMarkup(createElement(Grid, { columns: "single", gap: "0", as: "ul", className: "plugin-capability-item-list", dangerouslySetInnerHTML: { __html: `
                    <li class="plugin-capability-item">${renderToStaticMarkup(createElement(DisclosurePanel, { defaultOpen: true, summaryClassName: "plugin-capability-item-summary", summary: "FIXTURE_SUMMARY", children: "FIXTURE_BODY" })).replace("FIXTURE_SUMMARY", () => `
                        ${renderToStaticMarkup(createElement(Cluster, { wrap: "nowrap", gap: "tight", as: "span", className: "plugin-capability-item-name", dangerouslySetInnerHTML: { __html: `<code>${LONGEST_TOOL_NAME}</code>` } }))}
                        ${renderToStaticMarkup(createElement(Text, { role: "supporting", className: "plugin-capability-item-description", dangerouslySetInnerHTML: { __html: `Append one diary/report entry to memory and bind it to the current task automatically.` } }))}
                        ${renderToStaticMarkup(createElement(Inline<"span">, { align: "baseline", gap: "normal", as: "span", className: "plugin-capability-item-trailing", dangerouslySetInnerHTML: { __html: `<span class="chip chip--mono">MemoryEntryHandle</span>` } }))}

                      `).replace("FIXTURE_BODY", () => `
                      ${renderToStaticMarkup(createElement(Grid, { columns: "single", gap: "normal", className: "plugin-capability-item-body-content", dangerouslySetInnerHTML: { __html: `
                          <pre class="plugin-capability-signature">${LONGEST_METHOD_SIGNATURE}</pre>
                      ` } }))}
                    `)}</li>
                    <li class="plugin-capability-item">${renderToStaticMarkup(createElement(DisclosurePanel, { defaultOpen: false, summaryClassName: "plugin-capability-item-summary", summary: "FIXTURE_SUMMARY", children: "FIXTURE_BODY" })).replace("FIXTURE_SUMMARY", () => `
                        ${renderToStaticMarkup(createElement(Cluster, { wrap: "nowrap", gap: "tight", as: "span", className: "plugin-capability-item-name", dangerouslySetInnerHTML: { __html: `<code>memory.read</code>` } }))}
                        ${renderToStaticMarkup(createElement(Text, { role: "supporting", className: "plugin-capability-item-description", dangerouslySetInnerHTML: { __html: `Read one memory entry by durable identity.` } }))}

                      `).replace("FIXTURE_BODY", () => `
                    `)}</li>
                    <li class="plugin-capability-item">${renderToStaticMarkup(createElement(DisclosurePanel, { defaultOpen: false, summaryClassName: "plugin-capability-item-summary", summary: "FIXTURE_SUMMARY", children: "FIXTURE_BODY" })).replace("<details", '<details data-probe="long-collapsed"').replace("FIXTURE_SUMMARY", () => `
                        ${renderToStaticMarkup(createElement(Cluster, { wrap: "nowrap", gap: "tight", as: "span", className: "plugin-capability-item-name", dangerouslySetInnerHTML: { __html: `<code>im.feishu.profile.activate_for_task</code>` } }))}
                        ${renderToStaticMarkup(createElement(Text, { role: "supporting", className: "plugin-capability-item-description", dangerouslySetInnerHTML: { __html: `${LONGEST_TOOL_DESCRIPTION}` } }))}

                      `).replace("FIXTURE_BODY", () => `
                      ${renderToStaticMarkup(createElement(Grid, { columns: "single", gap: "normal", className: "plugin-capability-item-body-content", dangerouslySetInnerHTML: { __html: `
                          <pre class="plugin-capability-signature">${LONGEST_METHOD_SIGNATURE}</pre>
                      ` } }))}
                    `)}</li>
                    <li class="plugin-capability-item">${renderToStaticMarkup(createElement(DisclosurePanel, { defaultOpen: true, summaryClassName: "plugin-capability-item-summary", summary: "FIXTURE_SUMMARY", children: "FIXTURE_BODY" })).replace("<details", '<details data-probe="long-expanded"').replace("FIXTURE_SUMMARY", () => `
                        ${renderToStaticMarkup(createElement(Cluster, { wrap: "nowrap", gap: "tight", as: "span", className: "plugin-capability-item-name", dangerouslySetInnerHTML: { __html: `<code>im.weixin.profile.activate_for_task</code>` } }))}
                        ${renderToStaticMarkup(createElement(Text, { role: "supporting", className: "plugin-capability-item-description", dangerouslySetInnerHTML: { __html: `${LONGEST_TOOL_DESCRIPTION}` } }))}

                      `).replace("FIXTURE_BODY", () => `
                      ${renderToStaticMarkup(createElement(Grid, { columns: "single", gap: "normal", className: "plugin-capability-item-body-content", dangerouslySetInnerHTML: { __html: `
                          <pre class="plugin-capability-signature">${LONGEST_METHOD_SIGNATURE}</pre>
                      ` } }))}
                    `)}</li>
                  ` } }))}
                  ${renderToStaticMarkup(createElement(Grid, { columns: "single", gap: "tight", className: "plugin-capability-subsection", dangerouslySetInnerHTML: { __html: `
                    <span class="kicker">Handles</span>
                    ${renderToStaticMarkup(createElement(Grid, { columns: "single", gap: "0", as: "ul", className: "plugin-capability-item-list", dangerouslySetInnerHTML: { __html: `
                      <li class="plugin-capability-item">${renderToStaticMarkup(createElement(DisclosurePanel, { defaultOpen: true, summaryClassName: "plugin-capability-item-summary", summary: "FIXTURE_SUMMARY", children: "FIXTURE_BODY" })).replace("FIXTURE_SUMMARY", () => `
                          ${renderToStaticMarkup(createElement(Cluster, { wrap: "nowrap", gap: "tight", as: "span", className: "plugin-capability-item-name", dangerouslySetInnerHTML: { __html: `<code>MemoryEntryHandle</code>` } }))}
                          ${renderToStaticMarkup(createElement(Text, { role: "supporting", className: "plugin-capability-item-description", dangerouslySetInnerHTML: { __html: `Read, edit, or delete one durable memory entry.` } }))}
                          ${renderToStaticMarkup(createElement(Inline<"span">, { align: "baseline", gap: "normal", as: "span", className: "plugin-capability-item-trailing", dangerouslySetInnerHTML: { __html: `${renderToStaticMarkup(createElement(Text, { role: "supporting", className: "plugin-capability-note", dangerouslySetInnerHTML: { __html: `Durable control` } }))}` } }))}

                        `).replace("FIXTURE_BODY", () => `
                        ${renderToStaticMarkup(createElement(Grid, { columns: "single", gap: "normal", className: "plugin-capability-item-body-content", dangerouslySetInnerHTML: { __html: `
                            ${renderToStaticMarkup(createElement(Grid, { columns: "single", className: "plugin-capability-method-block", dangerouslySetInnerHTML: { __html: `
                              <span class="kicker">Methods</span>
                              ${renderToStaticMarkup(createElement(Grid, { columns: "single", gap: "loose", as: "ul", className: "plugin-capability-method-list", dangerouslySetInnerHTML: { __html: `
                                ${renderToStaticMarkup(createElement(Grid<"li">, { columns: "implicit", gap: "tight", as: "li", className: "plugin-capability-method", dangerouslySetInnerHTML: { __html: `
                                  ${renderToStaticMarkup(createElement(Grid, { columns: "implicit", align: "baseline", gap: "normal", className: "plugin-capability-method-head", dangerouslySetInnerHTML: { __html: `
                                    <code class="plugin-capability-method-name">edit</code>
                                    ${renderToStaticMarkup(createElement(Text, { role: "supporting", className: "plugin-capability-method-description", dangerouslySetInnerHTML: { __html: `Edit entry fields without replacing unspecified fields.` } }))}
                                  ` } }))}
                                  <pre class="plugin-capability-signature">${LONGEST_METHOD_SIGNATURE}</pre>
                                ` } }))}
                              ` } }))}
                        ` } }))}
                        ` } }))}
                      `)}</li>
                    ` } }))}
                  ` } }))}
                </div>
              </section>

              <section class="plugin-capability-section" id="plugin-surface-memory">
                ${renderToStaticMarkup(createElement(Grid<"header">, { columns: "implicit", gap: "loose", as: "header", className: "plugin-capability-section-head", dangerouslySetInnerHTML: { __html: `
                  ${renderToStaticMarkup(createElement(Row<"h4">, { align: "center", gap: "normal", as: "h4", className: "plugin-capability-section-title", dangerouslySetInnerHTML: { __html: `<svg width="16" height="16"></svg>${LONGEST_SECTION_TITLE}` } }))}
                  ${renderToStaticMarkup(createElement(Text, { role: "metadata", className: "plugin-capability-count", dangerouslySetInnerHTML: { __html: `1` } }))}
                ` } }))}
                <div class="plugin-capability-section-body">
                  ${renderToStaticMarkup(createElement(Grid, { columns: "implicit", align: "baseline", className: "plugin-capability-fact", dangerouslySetInnerHTML: { __html: `
                    ${renderToStaticMarkup(createElement(Text, { role: "metadata", className: "plugin-capability-fact-name", dangerouslySetInnerHTML: { __html: `<code>${LONGEST_MESSAGE_NAME}</code>` } }))}
                    ${renderToStaticMarkup(createElement(Grid, { columns: "single", gap: "tight", as: "span", className: "plugin-capability-fact-value", dangerouslySetInnerHTML: { __html: `<span>${LONGEST_FACT_VALUE}</span>${renderToStaticMarkup(createElement(Text, { role: "supporting", className: "plugin-capability-note", dangerouslySetInnerHTML: { __html: `Contributed by llm_wiki` } }))}` } }))}
                  ` } }))}
                  ${renderToStaticMarkup(createElement(Text<"p">, { role: "supporting", as: "p", className: "plugin-capability-unavailable", dangerouslySetInnerHTML: { __html: `This version declares a memory runtime, but the loaded Registry reports none for it here.` } }))}
                </div>
              </section>

              <section class="plugin-capability-section" id="plugin-surface-ui">
                ${renderToStaticMarkup(createElement(Grid<"header">, { columns: "implicit", gap: "loose", as: "header", className: "plugin-capability-section-head", dangerouslySetInnerHTML: { __html: `
                  ${renderToStaticMarkup(createElement(Row<"h4">, { align: "center", gap: "normal", as: "h4", className: "plugin-capability-section-title", dangerouslySetInnerHTML: { __html: `<svg width="16" height="16"></svg>UI` } }))}
                  ${renderToStaticMarkup(createElement(Text, { role: "metadata", className: "plugin-capability-count", dangerouslySetInnerHTML: { __html: `1` } }))}
                ` } }))}
                <div class="plugin-capability-section-body">
                  ${renderToStaticMarkup(createElement(Grid, { columns: "implicit", align: "baseline", className: "plugin-capability-fact", dangerouslySetInnerHTML: { __html: `
                    ${renderToStaticMarkup(createElement(Text, { role: "metadata", className: "plugin-capability-fact-name", dangerouslySetInnerHTML: { __html: `<code>dashboard/index.html</code>` } }))}
                    ${renderToStaticMarkup(createElement(Grid, { columns: "single", gap: "tight", as: "span", className: "plugin-capability-fact-value", dangerouslySetInnerHTML: { __html: `Whole page` } }))}
                  ` } }))}
                </div>
              </section>
            ` } }))}
          ` } }))}
        </article>
      </div>
    </div>
  `;
}

type Rect = { left: number; right: number; top: number; bottom: number; width: number; height: number };

async function measure(page: Page) {
  return page.evaluate(
    ({ rowSelectors, cellSelectors }) => {
      const rect = (el: Element): Rect => {
        const r = el.getBoundingClientRect();
        return { left: r.left, right: r.right, top: r.top, bottom: r.bottom, width: r.width, height: r.height };
      };
      const describe = (el: Element) =>
        `${el.className || el.tagName.toLowerCase()}["${(el.textContent ?? "").trim().slice(0, 32)}"]`;

      const rows = rowSelectors.flatMap((selector) => [...document.querySelectorAll(selector)]);

      // A cell whose content is wider than its box has spilled over its
      // neighbour. This is the single failure mode behind every reported
      // overlap, so it is asserted once for every cell rather than per site.
      //
      // A cell that ends in an ellipsis is excluded, and only that: its content
      // is wider than its box by construction and the browser clips it, so it
      // reaches nobody's track. Excluding it by the declaration that clips it
      // means a cell cannot leave this check by any other route.
      const overflowing = cellSelectors
        .flatMap((selector) => [...document.querySelectorAll(selector)])
        .filter((el) => getComputedStyle(el).textOverflow !== "ellipsis")
        .filter((el) => el.scrollWidth > el.clientWidth + 1)
        .map((el) => `${describe(el)} content ${el.scrollWidth}px in ${el.clientWidth}px box`);

      // Two children of one row sharing screen area is the visible symptom.
      const overlapping: string[] = [];
      for (const row of rows) {
        const kids = [...row.children].map((el) => ({ el, r: rect(el) }));
        for (let i = 0; i < kids.length; i += 1) {
          for (let j = i + 1; j < kids.length; j += 1) {
            const a = kids[i].r;
            const b = kids[j].r;
            const overlapX = Math.min(a.right, b.right) - Math.max(a.left, b.left);
            const overlapY = Math.min(a.bottom, b.bottom) - Math.max(a.top, b.top);
            if (overlapX > 1 && overlapY > 1) {
              overlapping.push(`${describe(row)}: ${describe(kids[i].el)} over ${describe(kids[j].el)}`);
            }
          }
        }
      }

      // More children than declared tracks means the surplus lands in an
      // implicit cell, which is how the return badge ended up on its own line.
      const implicitCells = rows
        .map((row) => ({
          row,
          children: [...row.children].filter(child => getComputedStyle(child).position !== "absolute").length,
          tracks: getComputedStyle(row).gridTemplateColumns.split(" ").filter(Boolean).length,
        }))
        .filter((entry) => entry.children > entry.tracks)
        .map((entry) => `${describe(entry.row)}: ${entry.children} children in ${entry.tracks} tracks`);

      const region = document.querySelector(".plugin-detail-region");
      const firstTitle = document.querySelector(".plugin-capability-section-title");
      const firstCaret = document.querySelector(".perdura-disclosure-caret");
      const firstName = document.querySelector(".plugin-capability-item-name");
      const firstDescription = document.querySelector(".plugin-capability-item-description");
      const firstBodyContent = document.querySelector(".plugin-capability-item-body-content");
      const firstSummary = document.querySelector(".plugin-capability-item-summary");
      if (
        region === null ||
        firstTitle === null ||
        firstCaret === null ||
        firstName === null ||
        firstDescription === null ||
        firstBodyContent === null ||
        firstSummary === null
      ) {
        throw new Error("Plugin capability fixture is incomplete");
      }

      return {
        overflowing,
        overlapping,
        implicitCells,
        regionScrollWidth: region.scrollWidth,
        regionClientWidth: region.clientWidth,
        titleLeft: rect(firstTitle).left,
        summaryLeft: rect(firstSummary).left,
        summaryRight: rect(firstSummary).right,
        caretLeft: rect(firstCaret).left,
        caretRight: rect(firstCaret).right,
        frameCount: document.querySelectorAll("iframe").length,
        manifestRows: [...document.querySelectorAll(".plugin-capability-fact-name")].map(element => element.textContent),
        nameLeft: rect(firstName).left,
        descriptionTop: rect(firstDescription).top,
        nameTop: rect(firstName).top,
        // Text starts inside the padding box, so a wrapped description's
        // alignment is only visible once its own inset is accounted for.
        descriptionTextLeft:
          rect(firstDescription).left +
          Number.parseFloat(getComputedStyle(firstDescription).paddingLeft),
        nameTextLeft: (() => {
          const code = firstName.querySelector("code");
          if (code === null) {
            throw new Error("Contract row name is missing its identifier");
          }
          return rect(code).left;
        })(),
        bodyContentLeft: rect(firstBodyContent).left,
        summaryHeight: rect(firstSummary).height,
        longRows: ["long-collapsed", "long-expanded"].map((probe) => {
          const row = document.querySelector(`[data-probe="${probe}"]`);
          const description = row?.querySelector(".plugin-capability-item-description");
          if (row === null || row === undefined || description === null || description === undefined) {
            throw new Error(`Plugin capability fixture is missing probe ${probe}`);
          }
          const lineHeight = Number.parseFloat(
            getComputedStyle(description).lineHeight,
          );
          return {
            probe,
            // How many lines of its own type this row's one description occupies.
            descriptionLines: rect(description).height / lineHeight,
          };
        }),
      };
    },
    { rowSelectors: CONTENT_ROW_SELECTORS, cellSelectors: CELL_SELECTORS },
  );
}

describe("Plugin capability layout", () => {
  const renderPage = useStyledPage();

  async function measureAt(paneWidth: number) {
    return measure(await renderPage({
      harnessStyles: harnessStyles(paneWidth),
      markup: fixture(),
      viewport: { height: 1200, width: 1600 },
    }));
  }

  it("keeps every cell inside its own track at each pane width", async () => {
    for (const paneWidth of [1080, 780, 420]) {
      const layout = await measureAt(paneWidth);
      expect(layout.overflowing, `pane ${paneWidth}px`).toEqual([]);
      expect(layout.overlapping, `pane ${paneWidth}px`).toEqual([]);
    }
  });

  it("declares enough tracks for every child in the wide layout", async () => {
    const layout = await measureAt(780);
    expect(layout.implicitCells).toEqual([]);
  });

  it("aligns expanded content with the row name and keeps the chevron on the right", async () => {
    for (const paneWidth of [1080, 780, 420]) {
      const layout = await measureAt(paneWidth);
      expect(layout.titleLeft).toBeCloseTo(layout.summaryLeft, 0);
      expect(layout.nameLeft).toBeGreaterThan(layout.titleLeft);
      expect(layout.bodyContentLeft).toBeCloseTo(layout.nameLeft, 0);
      expect(layout.caretLeft).toBeGreaterThan(layout.nameLeft);
      expect(layout.caretRight).toBeLessThan(layout.summaryRight);
    }
  });

  it("keeps the UI manifest declaration visible without embedding an ownerless frame", async () => {
    for (const paneWidth of [1080, 780, 420]) {
      const layout = await measureAt(paneWidth);
      expect(layout.manifestRows).toContain("dashboard/index.html");
      expect(layout.frameCount).toBe(0);
    }
  });

  it("reaches the minimum touch target on an interactive row", async () => {
    for (const paneWidth of [1080, 780, 420]) {
      const layout = await measureAt(paneWidth);
      expect(layout.summaryHeight, `pane ${paneWidth}px`).toBeGreaterThanOrEqual(TOUCH_TARGET_MIN_PX);
    }
  });

  it("reflows the description under its own row name in the compact layout", async () => {
    const layout = await measureAt(420);
    expect(layout.descriptionTop).toBeGreaterThan(layout.nameTop);
    // Sharing the row's left edge, so the wrapped line reads as part of the row
    // above it rather than as a separately indented block.
    expect(layout.descriptionTextLeft).toBeCloseTo(layout.nameLeft, 0);
  });

  // A row is an entry in a list of what a package offers. It says its name and
  // one line about itself; a package whose tools carry paragraphs turned that
  // list into something to scroll past rather than read. The whole text is one
  // click away, in the row the reader opens.
  it("holds a collapsed row to one line however long its description", async () => {
    for (const paneWidth of [1080, 780, 420]) {
      const layout = await measureAt(paneWidth);
      const collapsed = layout.longRows.find((row) => row.probe === "long-collapsed");
      expect(collapsed?.descriptionLines, `pane ${paneWidth}px`).toBeLessThanOrEqual(1.2);
    }
  });

  // The same element, released rather than duplicated: an opened row grows its
  // own description to the whole sentence. A second copy in the body printed
  // every description that had never been clipped twice over.
  it("releases the whole description into the row a reader opens", async () => {
    const layout = await measureAt(780);
    const expanded = layout.longRows.find((row) => row.probe === "long-expanded");
    // Several lines, because it is the same long text with the room to be read.
    expect(expanded?.descriptionLines ?? 0).toBeGreaterThan(1.5);
  });

  it("never scrolls the detail region sideways", async () => {
    for (const paneWidth of [1080, 780, 420]) {
      const layout = await measureAt(paneWidth);
      expect(layout.regionScrollWidth, `pane ${paneWidth}px`).toBeLessThanOrEqual(
        layout.regionClientWidth + 1,
      );
    }
  });
});
