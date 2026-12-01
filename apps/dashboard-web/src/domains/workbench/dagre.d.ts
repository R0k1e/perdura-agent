// `@dagrejs/dagre@2` declares `"types": "index.d.ts"` in its package manifest,
// but ships no such file (its published `files` list is `dist/` only), and no
// `@types/dagre` is installed. This is the package's own surface as this
// repository uses it: layout in, coordinates out. It declares exactly the
// members `workPlanLayout.ts` calls, so a call this file does not describe is
// a compile error rather than an `any`.
declare module "@dagrejs/dagre" {
  export interface DagrePoint {
    readonly x: number;
    readonly y: number;
  }

  /** A laid-out node. `x`/`y` are the node's CENTRE, not its top-left corner. */
  export interface DagreNode {
    readonly x: number;
    readonly y: number;
    readonly width: number;
    readonly height: number;
  }

  /**
   * A laid-out edge. `points` is the polyline dagre routed through the gaps it
   * reserved between ranks, by way of its own dummy nodes.
   */
  export interface DagreEdge {
    readonly points?: readonly DagrePoint[];
  }

  export interface DagreGraphLabel {
    readonly rankdir: string;
    readonly nodesep: number;
    readonly ranksep: number;
    readonly marginx: number;
    readonly marginy: number;
  }

  /** The graph label after `layout()` has written the laid-out extent onto it. */
  export interface DagreGraphExtent {
    readonly width?: number;
    readonly height?: number;
  }

  export interface DagreNodeLabel {
    readonly width: number;
    readonly height: number;
  }

  export interface DagreEdgeName {
    readonly v: string;
    readonly w: string;
  }

  export interface DagreGraph {
    setGraph(label: DagreGraphLabel): void;
    setDefaultEdgeLabel(factory: () => Record<string, never>): void;
    setNode(id: string, label: DagreNodeLabel): void;
    setEdge(source: string, target: string): void;
    node(id: string): DagreNode | undefined;
    edge(name: DagreEdgeName): DagreEdge | undefined;
    graph(): DagreGraphExtent;
  }

  const graphlib: {
    Graph: new (options?: { multigraph?: boolean }) => DagreGraph;
  };

  const layout: (graph: DagreGraph) => void;

  const dagre: { graphlib: typeof graphlib; layout: typeof layout };
  export default dagre;
}
