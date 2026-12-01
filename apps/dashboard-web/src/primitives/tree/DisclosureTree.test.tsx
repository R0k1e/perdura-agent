// @vitest-environment jsdom

import { act, useState } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { DisclosureTree, DisclosureTreeNode } from "./DisclosureTree";

/**
 * A minimal stand-in for a real caller (Jobs rail, Files tree, scope tree,
 * tool permission tree, plugin package file tree): `expanded` is caller-owned
 * state flipped from `onActivate`, exactly how every `DisclosureTree` caller
 * in the dashboard wires it.
 */
function CollapsibleBranchFixture({
  scrollRootRef,
}: {
  scrollRootRef: { current: HTMLDivElement | null };
}) {
  const [expanded, setExpanded] = useState(true);
  return (
    <div
      ref={(node) => {
        scrollRootRef.current = node;
      }}
      style={{ overflowY: "auto" }}
    >
      <DisclosureTree>
        <DisclosureTreeNode
          depth={0}
          expanded={expanded}
          kind="branch"
          label="Row the reader is looking at"
          onActivate={() => setExpanded((open) => !open)}
        >
          <DisclosureTreeNode depth={1} kind="leaf" label="default task" />
        </DisclosureTreeNode>
      </DisclosureTree>
    </div>
  );
}

describe("DisclosureTree", () => {
  beforeEach(() => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  });

  afterEach(() => {
    document.body.innerHTML = "";
  });

  it("uses one node contract for nested directories and files", async () => {
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);

    await act(async () => {
      root.render(
        <DisclosureTree>
          <DisclosureTreeNode kind="branch" depth={0} expanded label="local">
            <DisclosureTreeNode kind="branch" depth={1} expanded label="calm-cedar-672">
              <DisclosureTreeNode
                kind="branch"
                depth={2}
                expanded
                label="BLOCKED / FAILED"
                marker={<span data-testid="status-marker" />}
              >
                <DisclosureTreeNode kind="leaf" depth={3} label="default task" />
              </DisclosureTreeNode>
            </DisclosureTreeNode>
          </DisclosureTreeNode>
        </DisclosureTree>,
      );
    });

    const nodes = [...container.querySelectorAll<HTMLElement>(".tree-node")];
    expect(nodes).toHaveLength(4);
    expect(nodes.map((node) => node.dataset.kind)).toEqual([
      "branch",
      "branch",
      "branch",
      "leaf",
    ]);
    expect(nodes.map((node) => node.dataset.depth)).toEqual(["0", "1", "2", "3"]);
    expect(nodes.every((node) => node.querySelector(".tree-node-row") !== null)).toBe(true);
    expect(nodes.every((node) => node.querySelector(".tree-node-body") !== null)).toBe(true);
    expect(
      container.querySelector("[data-testid=status-marker]")?.closest(".tree-node-body"),
    ).not.toBeNull();
    expect(container.querySelector("[data-testid=status-marker]")?.closest(".tree-node-row"))
      .not.toBeNull();
    expect(
      container.querySelector("[data-testid=status-marker]")?.closest(".tree-node-body")?.querySelector(
        ".tree-node-label",
      ),
    ).not.toBeNull();
    expect(container.querySelectorAll('[data-guide-owner="children"]').length).toBe(3);
    expect(container.querySelectorAll(".tree-node--leaf .tree-node-children")).toHaveLength(0);
    expect(container.querySelector(".tree-node.has-children")?.className).toContain(
      "has-children",
    );

    await act(async () => {
      root.unmount();
    });
  });

  it("anchors each directory guide to its own leading cell", async () => {
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);

    await act(async () => {
      root.render(
        <DisclosureTree>
          <DisclosureTreeNode kind="branch" depth={2} expanded label="BLOCKED / FAILED">
            <DisclosureTreeNode kind="leaf" depth={3} label="default task" />
          </DisclosureTreeNode>
        </DisclosureTree>,
      );
    });

    const directory = container.querySelector<HTMLElement>(".tree-node.has-children");
    expect(directory?.dataset.depth).toBe("2");
    expect(directory?.querySelector("[data-guide-owner=children]")).not.toBeNull();

    await act(async () => {
      root.unmount();
    });
  });

  it("does not create a guide or child container for a collapsed directory", async () => {
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);

    await act(async () => {
      root.render(
        <DisclosureTree>
          <DisclosureTreeNode kind="branch" depth={0} expanded={false} label="Installed">
            <DisclosureTreeNode kind="leaf" depth={1} label="Observability" />
          </DisclosureTreeNode>
        </DisclosureTree>,
      );
    });

    const directory = container.querySelector<HTMLElement>(".tree-node--branch");
    expect(directory?.getAttribute("aria-expanded")).toBe("false");
    expect(directory?.querySelector(".tree-node-children")).toBeNull();
    expect(container.querySelector("[data-guide-owner=children]")).toBeNull();
    expect(container.querySelector(".tree-node--leaf")).toBeNull();

    await act(async () => {
      root.unmount();
    });
  });

  it("keeps the activated row at the same viewport offset when collapsing shrinks the tree", async () => {
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);
    const scrollRootRef: { current: HTMLDivElement | null } = { current: null };

    await act(async () => {
      root.render(<CollapsibleBranchFixture scrollRootRef={scrollRootRef} />);
    });

    const scrollRoot = scrollRootRef.current;
    const row = container.querySelector<HTMLElement>('[data-row-surface="shared"]');
    if (scrollRoot === null || row === null) {
      throw new Error("Fixture did not render a scroll root and an activatable row");
    }

    // A scroll container whose content currently overflows it, so a shrink
    // from collapsing this branch's children is what would otherwise clamp
    // its scrollTop and bounce the row the reader is looking at — the same
    // setup `DisclosurePanel.test.tsx` and `ClampedBlock.test.tsx` use.
    Object.defineProperty(scrollRoot, "scrollHeight", { configurable: true, value: 1000 });
    Object.defineProperty(scrollRoot, "clientHeight", { configurable: true, value: 400 });
    scrollRoot.scrollTop = 500;

    // The row's own viewport offset before the click (captured in
    // `handleActivate`) and after React re-renders with the children
    // collapsed (read in the `useLayoutEffect` keyed on `expanded`) — jsdom
    // performs no layout, so the two reads are stubbed directly.
    let rectCall = 0;
    const tops = [200, 50];
    Object.defineProperty(row, "getBoundingClientRect", {
      configurable: true,
      value: () => {
        const top = tops[Math.min(rectCall, tops.length - 1)];
        rectCall += 1;
        return { top, bottom: top, left: 0, right: 0, width: 0, height: 0, x: 0, y: top, toJSON() {} };
      },
    });

    await act(async () => {
      row.dispatchEvent(new MouseEvent("click", { bubbles: true, cancelable: true }));
    });

    expect(container.querySelector(".tree-node--branch")?.getAttribute("aria-expanded")).toBe(
      "false",
    );
    // The row moved from viewport offset 200 to 50 (a delta of -150) as a
    // side effect of the collapse; the anchor must claw exactly that back out
    // of the scroll container so the row does not appear to jump.
    expect(scrollRoot.scrollTop).toBe(500 - 150);

    await act(async () => {
      root.unmount();
    });
    container.remove();
  });
});

describe("DisclosureTreeNode row hover help", () => {
  let container: HTMLDivElement;
  let root: ReturnType<typeof createRoot>;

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

  it("renders a rowTitle through the styled tooltip primitive, not a native title, for an activatable row", () => {
    act(() => {
      root.render(
        <DisclosureTree>
          <DisclosureTreeNode
            depth={0}
            kind="leaf"
            label="A long task name"
            onActivate={vi.fn()}
            rowTitle="what happens next for this task"
          />
        </DisclosureTree>,
      );
    });
    const row = container.querySelector('[data-row-surface="shared"]');
    expect(row).not.toBeNull();
    expect(row?.getAttribute("title")).toBeNull();
    expect(row?.getAttribute("data-tooltip")).toBe("what happens next for this task");
  });

  it("renders a rowTitle through the styled tooltip primitive for a non-activatable row too", () => {
    act(() => {
      root.render(
        <DisclosureTree>
          <DisclosureTreeNode
            depth={0}
            kind="leaf"
            label="A folder"
            rowTitle="a note about this folder"
          />
        </DisclosureTree>,
      );
    });
    const row = container.querySelector('[data-row-surface="shared"]');
    expect(row?.getAttribute("title")).toBeNull();
    expect(row?.getAttribute("data-tooltip")).toBe("a note about this folder");
  });

  it("does not fabricate a tooltip when no rowTitle is given", () => {
    act(() => {
      root.render(
        <DisclosureTree>
          <DisclosureTreeNode depth={0} kind="leaf" label="No title here" onActivate={vi.fn()} />
        </DisclosureTree>,
      );
    });
    const row = container.querySelector('[data-row-surface="shared"]');
    expect(row?.getAttribute("data-tooltip")).toBeNull();
  });

  it("does not fabricate a tooltip when rowTitle is an empty string", () => {
    act(() => {
      root.render(
        <DisclosureTree>
          <DisclosureTreeNode
            depth={0}
            kind="leaf"
            label="Done task, no next action"
            onActivate={vi.fn()}
            rowTitle=""
          />
        </DisclosureTree>,
      );
    });
    const row = container.querySelector('[data-row-surface="shared"]');
    expect(row?.getAttribute("data-tooltip")).toBeNull();
  });

  it("an explicit string label still drives aria-label, not the tooltip primitive's own fallback", () => {
    act(() => {
      root.render(
        <DisclosureTree>
          <DisclosureTreeNode
            depth={0}
            kind="leaf"
            label="Visible label text"
            onActivate={vi.fn()}
            rowTitle="a different hover note"
          />
        </DisclosureTree>,
      );
    });
    const row = container.querySelector('[data-row-surface="shared"]');
    expect(row?.getAttribute("aria-label")).toBe("Visible label text");
    expect(row?.getAttribute("data-tooltip")).toBe("a different hover note");
  });
});
