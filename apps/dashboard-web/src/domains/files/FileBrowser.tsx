import { Grid, Inline, Row, Text } from "@/primitives/StyleUtilities";
import { File as FileIcon, FolderOpen, FolderSimple, Warning } from "@phosphor-icons/react";
import { formatByteSize } from "@/primitives/byteSize";
import { formatAbsoluteInstant } from "@/primitives/timeFormat";
import { Button } from "@/primitives/Button";
import { LoadingIndicator } from "@/primitives/LoadingIndicator";
import { SurfaceEmptyState } from "@/primitives/SurfaceEmptyState";
import { FailureNote } from "@/infra/platform/failurePresentation";
import { t } from "@/infra/i18n/t";
import type { DashboardFileTreeNodeViewOutput } from "@/generated/ui/schemas";

export type TreeLevelState = Readonly<{ nodes: DashboardFileTreeNodeViewOutput[] | null; isLoading: boolean; isError: boolean; failure: unknown }>;

export type SelectedFile = { path: string; name: string };

export function FileBrowser({ currentDirectory, levelsByDir, selected, onSelect, onOpenDirectory }: {
  currentDirectory: string;
  levelsByDir: Record<string, TreeLevelState>;
  selected: SelectedFile | null;
  onSelect: (file: SelectedFile) => void;
  onOpenDirectory: (directoryPath: string) => void;
}) {
  const level = levelsByDir[currentDirectory] ?? { nodes: null, isLoading: true, isError: false, failure: null };
  const selectedRootFileOwnsFailure = currentDirectory === "" && selected !== null && !selected.path.includes("/");
  return <Grid as="section" columns="single" gap="tight" className="files-group files-browser">
    {level.isLoading ? <LoadingIndicator label={t("files.tree.loading")} layout="block" />
      : level.isError ? <Row align="center" gap="tight" className={`perdura-text-supporting ${currentDirectory === "" ? "files-tree-error error-state" : "files-level-error error-state"}`}><Warning aria-hidden="true" size={16} />{selectedRootFileOwnsFailure ? <p role="status">{t("files.tree.error")}</p> : <FailureNote context={t("files.tree.error")} failure={level.failure} />}</Row>
      : (level.nodes ?? []).length === 0 ? <SurfaceEmptyState icon={<FolderOpen aria-hidden="true" size={20} />} title={t("files.tree.empty")} body={t("files.tree.emptyBody")} />
      : <><Grid columns="implicit" gap="normal" className="perdura-text-metadata files-browser-columns" aria-hidden="true"><span>{t("files.tree.name")}</span><span>{t("files.tree.size")}</span><span>{t("files.tree.modified")}</span></Grid><div>{(level.nodes ?? []).map((node) => {
        const isDirectory = node.kind === "dir";
        const isActive = !isDirectory && selected?.path === node.path;
        return <Grid as={Button} columns="implicit" gap="normal" align="center" key={node.path} variant="row" className={`files-node files-browser-row${isDirectory ? " is-dir" : ""}${isActive ? " is-active" : ""}`} aria-current={isActive ? "true" : undefined} onClick={() => isDirectory ? onOpenDirectory(node.path) : onSelect({ path: node.path, name: node.name })}>
          <Inline as="span" className="files-node-ico" aria-hidden="true">{isDirectory ? <FolderSimple size={17} /> : <FileIcon size={17} />}</Inline><span className="files-node-name">{node.name}</span><Text role="metadata" className="files-node-size">{node.size == null ? "" : formatByteSize(node.size)}</Text><Text role="metadata" className="files-node-modified">{node.modified_at == null ? "" : formatAbsoluteInstant(Date.parse(node.modified_at) / 1000)}</Text>
        </Grid>;
      })}</div></>}
  </Grid>;
}

/** Where the reader is below the root the dropdown beside it names. */
export function FileBreadcrumb({ directory, onOpenDirectory }: { directory: string; onOpenDirectory: (directoryPath: string) => void }) {
  const segments = directory === "" ? [] : directory.split("/");
  if (segments.length === 0) return null;
  return <Row as="nav" gap="tight-normal" className="files-breadcrumb" aria-label={t("files.tree.folderPath")}>{segments.map((name, index) => {
    const path = segments.slice(0, index + 1).join("/");
    return <span key={path}><span aria-hidden="true">/</span><Button variant="ghost" size="sm" aria-current={path === directory ? "location" : undefined} onClick={() => onOpenDirectory(path)}>{name}</Button></span>;
  })}</Row>;
}
