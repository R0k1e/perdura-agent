import { Grid, Stack } from "@/primitives/StyleUtilities";
import { useEffect, useRef } from "react";
import type { ContextFocus, ContextPage, ContextTarget } from "@/app/contextTarget";
import { useConnectionApi } from "@/app/useConnectionApi";
import { t } from "@/infra/i18n/t";
import { FilterToolbar } from "@/primitives/DashboardLayout";
import { Select } from "@/primitives/Select";
import { LoadingIndicator } from "@/primitives/LoadingIndicator";
import { SurfaceEmptyState } from "@/primitives/SurfaceEmptyState";
import { FolderOpen } from "@phosphor-icons/react";
import { useContextMemoryQuery } from "@/domains/memory/contextMemoryQueries";
import { FileBreadcrumb, FileBrowser } from "./FileBrowser";
import { memoryAwareFocus } from "./memoryFocus";
import { useFileOpen } from "./useFileOpen";
import { useContextFileRoots, useContextFileTree, useContextWorkspaceFolder } from "./contextFilesQueries";
import { ContextQueryView, SourceUnavailable } from "@/domains/personal/ContextQueryView";
import type { DashboardWorkspaceFolderView } from "@/generated/ui/schemas";
import { whenTruncated } from "@/primitives/tooltip";

type Navigate = (target: ContextTarget, page: ContextPage, focus?: ContextFocus | null) => void;

export function ContextFilesRoute({ target, focus, onNavigate }: { target: ContextTarget; focus: ContextFocus | null; onNavigate: Navigate }) {
  return <Stack gap="0" className="context-files"><FilesContent target={target} focus={focus} onNavigate={onNavigate} /></Stack>;
}

function FilesContent({ target, focus, onNavigate }: { target: ContextTarget; focus: ContextFocus | null; onNavigate: Navigate }) {
  const { api } = useConnectionApi(target.connectionId);
  const rootsQuery = useContextFileRoots(api, target);
  const workspaceFolder = useContextWorkspaceFolder(api, target);
  const memory = useContextMemoryQuery(api, target);
  const memoryRoot = memory.data?.available ? memory.data.memory_root ?? null : null;
  const requested = memoryAwareFocus(focus, memoryRoot);
  const memoryResolving = target.inferenceId === null && (focus?.kind === "memory_index" || focus?.kind === "memory") && memory.isPending;
  const roots = rootsQuery.data?.roots;
  const selectedRoot = requested === null ? roots?.[0] ?? null : roots?.find((candidate) => candidate.root === requested.root) ?? null;
  const directoryPath = requested?.kind === "file" ? requested.path.includes("/") ? requested.path.slice(0, requested.path.lastIndexOf("/")) : "" : requested?.path ?? "";
  const directory = selectedRoot === null ? null : { root: selectedRoot.root, path: directoryPath };
  const treeQuery = useContextFileTree(api, target, directory);
  const selectedFile = requested?.kind === "file" && selectedRoot !== null ? requested : null;
  const { openFile, dialog } = useFileOpen(api, (path) => navigate(path, "file"));
  const fileUrl = (path: string) => {
    if (directory === null || api === null) return null;
    const scope = `/ui-api/v1/contexts/${encodeURIComponent(target.contextId)}${target.inferenceId === null ? "" : `/inferences/${encodeURIComponent(target.inferenceId)}`}`;
    const params = new URLSearchParams({ root: directory.root, path });
    return api.url(`${scope}/files/content?${params}`);
  };
  const selectedPath = selectedFile?.path ?? null;
  const selectedUrl = selectedPath === null ? null : fileUrl(selectedPath);
  const openedSelection = useRef<string | null>(null);
  useEffect(() => {
    if (selectedUrl === openedSelection.current) return;
    openedSelection.current = selectedUrl;
    if (selectedUrl !== null && selectedPath !== null) void openFile(selectedUrl, selectedPath);
  }, [openFile, selectedUrl, selectedPath]);
  const navigate = (path: string, kind: "file" | "directory") => {
    if (directory === null || api === null) return;
    if (kind === "file" && directory.root === "workspace" && memoryRoot !== null && target.inferenceId === null && path.startsWith(`${memoryRoot}/`) && path.toLowerCase().endsWith(".md")) { onNavigate(target, "files", { kind: "memory", path: path.slice(memoryRoot.length + 1) }); return; }
    if (kind === "directory") { onNavigate(target, "files", { ...directory, path, kind }); return; }
    const url = fileUrl(path);
    if (url !== null) void openFile(url, path);
  };
  if (api === null) return <SourceUnavailable />;
  if (memoryResolving) return <LoadingIndicator layout="block" label={t("files.tree.loading")} />;
  return <ContextQueryView connectionId={target.connectionId} query={rootsQuery} pendingContent={<LoadingIndicator layout="block" label={t("files.tree.loading")} />}>{() => <>
    {roots?.length ? <FilterToolbar label={t("personal.views.files")} spacing="inset"><div className="context-files-root"><Select describedOptions ariaLabel={t("personal.fileRoot")} value={selectedRoot === null ? null : selectedRoot.root} placeholder={t("personal.fileRoot")} emptyOptionsMessage={t("personal.noFileRoots")}
      options={roots.map((root) => ({ value: root.root as string, label: t(`personal.fileRoots.${root.root}`), description: t(`personal.fileRootDescriptions.${root.root}`) }))}
      onChange={(value) => { const root = roots.find((candidate) => candidate.root === value); if (root !== undefined) onNavigate(target, "files", { kind: "directory", root: root.root, path: "" }); }} /></div>
      <FileBreadcrumb directory={directoryPath} onOpenDirectory={(path) => navigate(path, "directory")} />
    </FilterToolbar> : null}
    {workspaceFolder !== null && selectedRoot?.root === "workspace" ? <WorkspaceFolderNote folder={workspaceFolder} /> : null}
    {selectedRoot === null ? <SurfaceEmptyState icon={<FolderOpen aria-hidden="true" size={24} />} title={requested === null ? t("personal.filesEmptyTitle") : t("personal.fileRootUnavailable")} body={requested === null ? t("personal.filesEmptyBody") : roots?.length ? t("personal.fileRootUnavailableBody") : undefined} /> : <ContextQueryView connectionId={target.connectionId} query={treeQuery}>{() => <FileBrowser currentDirectory={directoryPath} selected={selectedFile === null ? null : { path: selectedFile.path, name: selectedFile.path.split("/").at(-1) ?? selectedFile.path }} levelsByDir={{ [directoryPath]: { nodes: treeQuery.data?.nodes ?? null, isLoading: treeQuery.isPending, isError: false, failure: null } }} onOpenDirectory={(path) => navigate(path, "directory")} onSelect={(file) => navigate(file.path, "file")} />}</ContextQueryView>}
    {dialog}
  </>}</ContextQueryView>;
}

/** The workspace root is a folder the person owns; say where it is. */
function WorkspaceFolderNote({ folder }: { folder: DashboardWorkspaceFolderView }) {
  return <Grid columns="single" gap="tight" className="perdura-text-metadata context-files-folder">
    <span className="context-files-folder-path">{t("personal.workspaceFolderPath")} <code {...whenTruncated()}>{folder.path}</code></span>
    {folder.git_repository ? <p>{t("personal.workspaceFolderGitHint")}</p> : null}
  </Grid>;
}
