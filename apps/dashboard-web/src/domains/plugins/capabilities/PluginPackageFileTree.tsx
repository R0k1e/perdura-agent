import { Text } from "@/primitives/StyleUtilities";
import {
  File as FileIcon,
  FolderOpen,
  FolderSimple,
} from "@phosphor-icons/react";
import { useState } from "react";
import { formatByteSize } from "@/primitives/byteSize";
import { fileCodeView } from "@/primitives/fileCodeView";
import { CodeBlock } from "@/primitives/CodeBlock";
import { DisclosureCaret } from "@/primitives/DisclosureCaret";
import { MarkdownBlock } from "@/primitives/MarkdownBlock";
import {
  DisclosureTree,
  DisclosureTreeNode,
} from "@/primitives/tree/DisclosureTree";
import { t } from "@/infra/i18n";
import { FailureNote } from "@/infra/platform/failurePresentation";
import type { ApiClient } from "@/infra/platform/apiClient";
import {
  buildPluginPackageFileTree,
  pluginPackageNodeSize,
  type PluginPackageFileEntry,
  type PluginPackageFileNode,
} from "../pluginPackageFileTree";
import { usePluginAssetQuery } from "../pluginRouteQueries";

// The one readable listing of package members. Skills and filesystem planes are
// two declarations over the same canonical membership and the same path-generic
// asset endpoint, so they read through one tree rather than two.

function PackageFilePreview({
  connectionId,
  name,
  path,
  routeApi,
  version,
}: {
  connectionId: string;
  name: string;
  path: string;
  routeApi: ApiClient;
  version: string;
}) {
  const assetQuery = usePluginAssetQuery(
    connectionId,
    name,
    version,
    path,
    true,
    routeApi,
  );
  if (assetQuery.isLoading) {
    return <Text as="p" role="supporting" className="plugin-capability-muted">{t("plugins.detail.skillFileLoading")}</Text>;
  }
  if (assetQuery.isError) {
    return (
      <FailureNote
        context={t("plugins.detail.skillFileError")}
        failure={assetQuery.error}
      />
    );
  }
  const body = assetQuery.data ?? "";
  if (path.toLowerCase().endsWith(".md")) {
    return <MarkdownBlock sourceToggle text={body} />;
  }
  return <CodeBlock code={body} {...fileCodeView(path)} />;
}

function PackageFileTreeNode({
  connectionId,
  depth,
  expanded,
  name,
  node,
  onToggle,
  routeApi,
  version,
}: {
  connectionId: string;
  depth: number;
  expanded: ReadonlySet<string>;
  name: string;
  node: PluginPackageFileNode;
  onToggle: (path: string) => void;
  routeApi: ApiClient;
  version: string;
}) {
  const isOpen = expanded.has(node.path);
  const size = formatByteSize(pluginPackageNodeSize(node));
  if (node.kind === "directory") {
    return (
      <DisclosureTreeNode
        depth={depth}
        expanded={isOpen}
        kind="branch"
        label={node.name}
        leading={<DisclosureCaret open={isOpen} />}
        marker={isOpen ? <FolderOpen size={15} /> : <FolderSimple size={15} />}
        onActivate={() => onToggle(node.path)}
        rowTitle={node.path}
        trailing={<Text role="metadata" className="plugin-skill-file-size">{size}</Text>}
      >
        {node.children.map((child) => (
          <PackageFileTreeNode
            connectionId={connectionId}
            depth={depth + 1}
            expanded={expanded}
            key={child.path}
            name={name}
            node={child}
            onToggle={onToggle}
            routeApi={routeApi}
            version={version}
          />
        ))}
      </DisclosureTreeNode>
    );
  }
  return (
    <DisclosureTreeNode
      depth={depth}
      kind="leaf"
      label={<code>{node.name}</code>}
      leading={<DisclosureCaret open={isOpen} />}
      marker={<FileIcon size={15} />}
      onActivate={() => onToggle(node.path)}
      overlay={
        isOpen ? (
          <div className="plugin-skill-file-preview">
            <PackageFilePreview
              connectionId={connectionId}
              name={name}
              path={node.path}
              routeApi={routeApi}
              version={version}
            />
          </div>
        ) : null
      }
      rowTitle={node.path}
      trailing={<Text role="metadata" className="plugin-skill-file-size">{size}</Text>}
    />
  );
}

export function PluginPackageFileTree({
  connectionId,
  directory,
  files,
  name,
  routeApi,
  version,
}: {
  connectionId: string;
  directory: string;
  files: readonly PluginPackageFileEntry[];
  name: string;
  routeApi: ApiClient;
  version: string;
}) {
  const [expanded, setExpanded] = useState<ReadonlySet<string>>(new Set());
  const nodes = buildPluginPackageFileTree(files, directory);
  function toggle(path: string): void {
    setExpanded((current) => {
      const next = new Set(current);
      if (next.has(path)) {
        next.delete(path);
        return next;
      }
      next.add(path);
      return next;
    });
  }
  return (
    <DisclosureTree className="plugin-skill-file-tree">
      {nodes.map((node) => (
        <PackageFileTreeNode
          connectionId={connectionId}
          depth={0}
          expanded={expanded}
          key={node.path}
          name={name}
          node={node}
          onToggle={toggle}
          routeApi={routeApi}
          version={version}
        />
      ))}
    </DisclosureTree>
  );
}
