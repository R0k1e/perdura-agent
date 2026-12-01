export type PluginPackageFileEntry = {
  readonly path: string;
  readonly size: number;
};

export type PluginPackageFileNode =
  | {
      readonly kind: "directory";
      readonly path: string;
      readonly name: string;
      readonly children: readonly PluginPackageFileNode[];
    }
  | {
      readonly kind: "file";
      readonly path: string;
      readonly name: string;
      readonly size: number;
    };

type DirectoryDraft = {
  readonly directories: Map<string, DirectoryDraft>;
  readonly files: PluginPackageFileEntry[];
};

function emptyDraft(): DirectoryDraft {
  return { directories: new Map(), files: [] };
}

// Directories before files, then by name — the ordering every file browser
// uses, so the listing reads the way its content actually is.
function compareNodes(left: PluginPackageFileNode, right: PluginPackageFileNode): number {
  if (left.kind !== right.kind) {
    return left.kind === "directory" ? -1 : 1;
  }
  return left.name.localeCompare(right.name);
}

function materialise(draft: DirectoryDraft, prefix: string): readonly PluginPackageFileNode[] {
  const directories: PluginPackageFileNode[] = [...draft.directories.entries()].map(
    ([name, child]) => ({
      kind: "directory",
      name,
      path: `${prefix}${name}`,
      children: materialise(child, `${prefix}${name}/`),
    }),
  );
  const files: PluginPackageFileNode[] = draft.files.map((entry) => ({
    kind: "file",
    name: entry.path.slice(entry.path.lastIndexOf("/") + 1),
    path: entry.path,
    size: entry.size,
  }));
  return [...directories, ...files].sort(compareNodes);
}

/**
 * Derive a directory hierarchy from a flat package-member listing.
 *
 * This is not the same knowledge as `domains/files/filesTree.ts`, which
 * flattens a hierarchy the backend already resolved and loads each level on
 * demand. Here the whole listing arrives at once, carries no kind, and the
 * structure has to be read out of the paths themselves.
 *
 * No filtering happens here. Which files belong to a package is decided by the
 * archive authority on the backend; dropping entries in the renderer would put
 * the tree and the section count out of step with each other.
 */
export function buildPluginPackageFileTree(
  entries: readonly PluginPackageFileEntry[],
  directory: string,
): readonly PluginPackageFileNode[] {
  const root = emptyDraft();
  for (const entry of entries) {
    if (!entry.path.startsWith(directory)) {
      continue;
    }
    const relative = entry.path.slice(directory.length);
    if (relative === "") {
      continue;
    }
    const segments = relative.split("/");
    let cursor = root;
    for (const segment of segments.slice(0, -1)) {
      const existing = cursor.directories.get(segment);
      if (existing !== undefined) {
        cursor = existing;
        continue;
      }
      const created = emptyDraft();
      cursor.directories.set(segment, created);
      cursor = created;
    }
    cursor.files.push(entry);
  }
  return materialise(root, directory);
}

/** Total bytes beneath one node, so a directory row can state its own weight. */
export function pluginPackageNodeSize(node: PluginPackageFileNode): number {
  if (node.kind === "file") {
    return node.size;
  }
  return node.children.reduce((total, child) => total + pluginPackageNodeSize(child), 0);
}

/** The package-relative directory holding one file, or "" at the package root. */
export function packageFileDirectory(filePath: string): string {
  const separatorIndex = filePath.lastIndexOf("/");
  if (separatorIndex < 0) {
    return "";
  }
  return filePath.slice(0, separatorIndex + 1);
}

/** One declared directory as the prefix its members share. */
export function packageDirectoryPrefix(directory: string): string {
  if (directory === "" || directory.endsWith("/")) {
    return directory;
  }
  return `${directory}/`;
}
