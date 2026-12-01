import { describe, expect, it } from "vitest";
import {
  buildPluginPackageFileTree,
  pluginPackageNodeSize,
  packageDirectoryPrefix,
  packageFileDirectory,
  type PluginPackageFileEntry,
  type PluginPackageFileNode,
} from "./pluginPackageFileTree";

// The real llm-wiki member listing: an Agent Plugins manifest at the package
// root, the Perdura entrypoint under `dev.perdura/`, and the Skill in its own
// directory under `skills/`.
const LLM_WIKI_MEMBERS: readonly PluginPackageFileEntry[] = [
  { path: "dev.perdura/plugin.py", size: 2100 },
  { path: "docs.py", size: 3542 },
  { path: "memory_driver.py", size: 30249 },
  { path: "plugin.json", size: 707 },
  { path: "seeds/context_memory/.gitkeep", size: 0 },
  { path: "skills/llm-wiki/SKILL.md", size: 1500 },
];

function leafPaths(nodes: readonly PluginPackageFileNode[]): string[] {
  return nodes.flatMap((node) =>
    node.kind === "file" ? [node.path] : leafPaths(node.children),
  );
}

describe("buildPluginPackageFileTree", () => {
  it("preserves every input file exactly once", () => {
    const tree = buildPluginPackageFileTree(LLM_WIKI_MEMBERS, "");

    expect(leafPaths(tree).sort()).toEqual(LLM_WIKI_MEMBERS.map((e) => e.path).sort());
  });

  it("derives one node per path segment", () => {
    const tree = buildPluginPackageFileTree(LLM_WIKI_MEMBERS, "");
    const seeds = tree.find((node) => node.name === "seeds");

    expect(seeds?.kind).toBe("directory");
    const contextMemory = seeds?.kind === "directory" ? seeds.children[0] : null;
    expect(contextMemory?.name).toBe("context_memory");
    expect(contextMemory?.kind).toBe("directory");
    const gitkeep = contextMemory?.kind === "directory" ? contextMemory.children[0] : null;
    expect(gitkeep?.name).toBe(".gitkeep");
    expect(gitkeep?.path).toBe("seeds/context_memory/.gitkeep");
  });

  it("merges siblings that share a directory instead of repeating it", () => {
    const tree = buildPluginPackageFileTree(
      [
        { path: "refs/a.md", size: 1 },
        { path: "refs/b.md", size: 2 },
        { path: "refs/deep/c.md", size: 4 },
      ],
      "",
    );

    expect(tree).toHaveLength(1);
    expect(tree[0].name).toBe("refs");
    expect(tree[0].kind === "directory" ? tree[0].children.map((c) => c.name) : []).toEqual([
      "deep",
      "a.md",
      "b.md",
    ]);
  });

  it("orders directories before files, then by name without regard to case", () => {
    const tree = buildPluginPackageFileTree(LLM_WIKI_MEMBERS, "");

    // Case-insensitive, as a file browser sorts. The entrypoint is called out
    // on its own row above the tree, so it needs no ordering privilege here.
    expect(tree.map((node) => node.name)).toEqual([
      "dev.perdura",
      "seeds",
      "skills",
      "docs.py",
      "memory_driver.py",
      "plugin.json",
    ]);
  });

  it("keeps only the members beneath the Skill's own directory", () => {
    const tree = buildPluginPackageFileTree(
      [
        { path: "plugin.py", size: 10 },
        { path: "skills/authoring/SKILL.md", size: 20 },
        { path: "skills/authoring/refs/deep.md", size: 30 },
      ],
      "skills/authoring/",
    );

    expect(leafPaths(tree).sort()).toEqual([
      "skills/authoring/SKILL.md",
      "skills/authoring/refs/deep.md",
    ]);
  });

  it("returns nothing for an empty listing", () => {
    expect(buildPluginPackageFileTree([], "")).toEqual([]);
  });
});

describe("pluginPackageNodeSize", () => {
  it("sums every descendant so a directory states its own weight", () => {
    const tree = buildPluginPackageFileTree(
      [
        { path: "refs/a.md", size: 100 },
        { path: "refs/deep/b.md", size: 20 },
        { path: "refs/deep/c.md", size: 3 },
      ],
      "",
    );

    expect(pluginPackageNodeSize(tree[0])).toBe(123);
  });

  it("reports a file's own size", () => {
    const tree = buildPluginPackageFileTree([{ path: "a.md", size: 42 }], "");

    expect(pluginPackageNodeSize(tree[0])).toBe(42);
  });
});

describe("packageFileDirectory", () => {
  it("is empty for an entrypoint at the package root", () => {
    expect(packageFileDirectory("SKILL.md")).toBe("");
  });

  it("is the entrypoint's own directory when the Skill has one", () => {
    expect(packageFileDirectory("skills/plugin_authoring/SKILL.md")).toBe(
      "skills/plugin_authoring/",
    );
  });
});

describe("packageDirectoryPrefix", () => {
  it("closes a declared directory so its members share the prefix", () => {
    expect(packageDirectoryPrefix("seeds/context_memory")).toBe("seeds/context_memory/");
    expect(packageDirectoryPrefix("seeds/context_memory/")).toBe("seeds/context_memory/");
  });

  it("leaves the package root as the empty prefix", () => {
    expect(packageDirectoryPrefix("")).toBe("");
  });
});
