// @vitest-environment jsdom

import { act } from "react";
import { createRoot } from "react-dom/client";
import type { Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it } from "vitest";
import { terms } from "@/infra/i18n/domains/terms";
import { Term, TermGlossary } from "./Term";
import type { TermKey } from "./Term";

declare global {
  var IS_REACT_ACT_ENVIRONMENT: boolean | undefined;
}

globalThis.IS_REACT_ACT_ENVIRONMENT = true;

type Mounted = { container: HTMLDivElement; root: Root };

const mounted: Mounted[] = [];

function mountTerm(term: TermKey): Mounted {
  const container = document.createElement("div");
  document.body.appendChild(container);
  const root = createRoot(container);
  act(() => {
    root.render(<Term term={term} />);
  });
  const entry: Mounted = { container, root };
  mounted.push(entry);
  return entry;
}

afterEach(() => {
  while (mounted.length > 0) {
    const entry = mounted.pop();
    if (entry === undefined) {
      continue;
    }
    act(() => entry.root.unmount());
    entry.container.remove();
  }
});

describe("Term", () => {
  it("renders the bare word, never the authored sentence beside it", () => {
    const { container } = mountTerm("job");

    expect(container.textContent).toContain("Job");
    expect(container.textContent).not.toContain(terms.job);
    expect(container.querySelector(".perdura-term-sentence")).toBeNull();
  });

  it("carries the term's one authored sentence in the permanent ? affordance", () => {
    const { container } = mountTerm("event");

    const helpButton = container.querySelector(".perdura-term-help");
    expect(helpButton).not.toBeNull();
    expect(helpButton?.getAttribute("aria-label")).toBe(terms.event);
    expect(helpButton?.getAttribute("data-tooltip")).toBe(terms.event);
  });

  it("presents the same bare-word-plus-affordance shape on every render, with no first-sight distinction", () => {
    // Two separate instances of the same term, mounted one after the other —
    // the scenario that used to compete for a session-wide "first sight".
    // Both must look identical: there is no longer a first render and a
    // later one, only ever the one shape.
    const first = mountTerm("handle");
    const second = mountTerm("handle");

    for (const { container } of [first, second]) {
      expect(container.textContent).toContain("Handle");
      expect(container.querySelector(".perdura-term-sentence")).toBeNull();
      const helpButton = container.querySelector(".perdura-term-help");
      expect(helpButton?.getAttribute("aria-label")).toBe(terms.handle);
    }
  });

  it("explains every instance of a term rendered in one commit, not just one of them", () => {
    // A list mounting many rows carrying the same term in a single commit —
    // under the old first-sight mechanism, only one of these rows would have
    // carried the sentence. Now every row carries the same bare word and the
    // same permanent affordance; none of them is privileged.
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);
    act(() => {
      root.render(
        <ul>
          {[0, 1, 2, 3, 4].map((row) => (
            <li key={row}>
              <Term term="access" />
            </li>
          ))}
        </ul>,
      );
    });
    mounted.push({ container, root });

    expect(container.querySelectorAll(".perdura-term-word")).toHaveLength(5);
    expect(container.querySelectorAll(".perdura-term-help")).toHaveLength(5);
    expect(container.querySelectorAll(".perdura-term-sentence")).toHaveLength(0);
    for (const helpButton of container.querySelectorAll(".perdura-term-help")) {
      expect(helpButton.getAttribute("aria-label")).toBe(terms.access);
    }
  });
});

// floating-ui observes element size to keep the popover placed; jsdom lacks
// ResizeObserver, so it is stubbed for these behaviour tests the same way
// AnchoredPopover.test.tsx stubs it for its own direct consumer.
class TestResizeObserver implements ResizeObserver {
  observe() {}
  unobserve() {}
  disconnect() {}
}

function mountGlossary(props: { ariaLabel: string; terms: readonly TermKey[] }): Mounted {
  const container = document.createElement("div");
  document.body.appendChild(container);
  const root = createRoot(container);
  act(() => {
    root.render(<TermGlossary ariaLabel={props.ariaLabel} terms={props.terms} />);
  });
  const entry: Mounted = { container, root };
  mounted.push(entry);
  return entry;
}

describe("TermGlossary", () => {
  const originalResizeObserver = globalThis.ResizeObserver;

  beforeEach(() => {
    globalThis.ResizeObserver = TestResizeObserver;
  });

  afterEach(() => {
    globalThis.ResizeObserver = originalResizeObserver;
  });

  it("renders exactly one ? affordance for every term it collects", () => {
    const { container } = mountGlossary({ ariaLabel: "This page's terms", terms: ["task", "state"] });

    expect(container.querySelectorAll(".perdura-term-help")).toHaveLength(1);
    expect(container.querySelector(".perdura-term-word")).toBeNull();
    expect(document.querySelector('[role="dialog"]')).toBeNull();
  });

  it("lists every collected term's word and its one authored sentence when activated", () => {
    const { container } = mountGlossary({ ariaLabel: "This page's terms", terms: ["task", "state"] });

    const trigger = container.querySelector<HTMLButtonElement>(".perdura-term-help");
    expect(trigger).not.toBeNull();
    act(() => {
      trigger?.dispatchEvent(new MouseEvent("click", { bubbles: true }));
    });

    const panel = document.querySelector('[role="dialog"]');
    expect(panel).not.toBeNull();
    expect(panel?.textContent).toContain("Task");
    expect(panel?.textContent).toContain(terms.task);
    expect(panel?.textContent).toContain("State");
    expect(panel?.textContent).toContain(terms.state);
  });

  it("closes on Escape, through the shared AnchoredPopover authority", () => {
    const { container } = mountGlossary({ ariaLabel: "This page's terms", terms: ["task", "state"] });

    const trigger = container.querySelector<HTMLButtonElement>(".perdura-term-help");
    act(() => {
      trigger?.dispatchEvent(new MouseEvent("click", { bubbles: true }));
    });
    expect(document.querySelector('[role="dialog"]')).not.toBeNull();

    act(() => {
      document.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true }));
    });
    expect(document.querySelector('[role="dialog"]')).toBeNull();
  });
});
