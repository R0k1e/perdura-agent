import { Inline, Row, Stack } from "@/primitives/StyleUtilities";
import {
  Children,
  useLayoutEffect,
  useRef,
  type CSSProperties,
  type ReactNode,
} from "react";
import { Button } from "@/primitives/Button";
import { useScrollAnchor } from "@/primitives/scrollAnchor";
import { tooltip } from "@/primitives/tooltip";

export type DisclosureTreeNodeKind = "branch" | "leaf";

type TreeNodeStyle = CSSProperties & {
  "--tree-depth": number;
};

export type DisclosureTreeNodeProps = {
  kind: DisclosureTreeNodeKind;
  depth: number;
  expanded?: boolean;
  label: ReactNode;
  leading?: ReactNode;
  marker?: ReactNode;
  trailing?: ReactNode;
  overlay?: ReactNode;
  rowTitle?: string;
  onActivate?: () => void;
  children?: ReactNode;
};

function joinClassNames(...classNames: Array<string | undefined>): string {
  return classNames.filter((className): className is string => className !== undefined).join(" ");
}

function TreeNodeRowContent({
  label,
  leading,
  marker,
  trailing,
}: Pick<DisclosureTreeNodeProps, "label" | "leading" | "marker" | "trailing">) {
  return (
    <>
      <span className="tree-node-leading">{leading}</span>
      <Inline as="span" align="center" gap="tight" className="tree-node-body">
        {marker !== undefined ? <span className="tree-node-marker">{marker}</span> : null}
        <span className="tree-node-label">{label}</span>
        {trailing !== undefined ? <span className="tree-node-trailing">{trailing}</span> : null}
      </Inline>
    </>
  );
}

export function DisclosureTreeNode({
  kind,
  depth,
  expanded = false,
  label,
  leading,
  marker,
  trailing,
  overlay,
  rowTitle,
  onActivate,
  children,
}: DisclosureTreeNodeProps) {
  const childNodes = Children.toArray(children);
  const hasVisibleChildren = kind === "branch" && expanded && childNodes.length > 0;
  const nodeClassName = joinClassNames(
    "tree-node",
    `tree-node--${kind}`,
    hasVisibleChildren ? "has-children" : undefined,
  );
  const rowClassNames = "tree-node-row";
  const style: TreeNodeStyle = { "--tree-depth": depth };
  const rowContent = (
    <TreeNodeRowContent label={label} leading={leading} marker={marker} trailing={trailing} />
  );
  // Collapsing a branch's children shrinks the tree beneath this row; without
  // this the browser clamps scrollTop back and bounces whatever row the
  // reader was looking at, same failure `DisclosurePanel` and `ClampedBlock`
  // guard against with the identical math shared from scrollAnchor.ts.
  const rowRef = useRef<HTMLElement | null>(null);
  const scrollAnchor = useScrollAnchor();
  useLayoutEffect(() => {
    scrollAnchor.restore(rowRef.current);
  }, [expanded, scrollAnchor.restore]);
  function setRowRef(node: HTMLElement | null) {
    rowRef.current = node;
  }
  function handleActivate() {
    scrollAnchor.capture(rowRef.current);
    onActivate?.();
  }
  // The row's hover help renders through primitives/tooltip.ts's tooltip()
  // — the same token-styled `[data-tooltip]` popup every other interactive
  // rail control uses — never a native `title=`. Spread before the row's own
  // `aria-label` (Button branch) so that explicit, label-derived value keeps
  // winning; tooltip()'s own `aria-label` is a fallback for rows that don't
  // compute one, not an override of one that already exists.
  const tooltipAttrs = rowTitle ? tooltip(rowTitle) : {};
  const row =
    onActivate === undefined ? (
      <div
        {...tooltipAttrs}
        className={rowClassNames}
        data-row-surface="shared"
        ref={setRowRef}
      >
        {rowContent}
      </div>
    ) : (
      <Button
        {...tooltipAttrs}
        aria-label={typeof label === "string" ? label : undefined}
        aria-expanded={kind === "branch" ? expanded : undefined}
        className={rowClassNames}
        data-row-surface="shared"
        onClick={handleActivate}
        ref={setRowRef}
        variant="tree"
      >
        {rowContent}
      </Button>
    );

  return (
    <li
      aria-expanded={kind === "branch" ? expanded : undefined}
      aria-level={depth + 1}
      // No caller selects a node, so the item stays explicitly unselected.
      aria-selected={false}
      className={nodeClassName}
      data-depth={depth}
      data-kind={kind}
      role="treeitem"
      style={style}
    >
      <Row align="stretch" className="tree-node-row-shell">
        {row}
      </Row>
      {overlay}
      {hasVisibleChildren ? (
        <ul className="tree-node-children" data-guide-owner="children" role="group">
          {childNodes}
        </ul>
      ) : null}
    </li>
  );
}

export function DisclosureTree({
  children,
  className,
}: {
  children: ReactNode;
  className?: string;
}) {
  return (
    <Stack as="ul" gap="0" className={joinClassNames("tree-root", className)} role="tree">
      {children}
    </Stack>
  );
}
