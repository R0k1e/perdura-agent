import type { ContextFocus } from "@/app/contextTarget";

/**
 * Memory is an ordinary folder of the workspace: a link to the memory index or to a
 * memory page lands in that real directory (`memoryRoot`, as the memory read states it).
 */
export function memoryAwareFocus(focus: ContextFocus | null, memoryRoot: string | null): Extract<ContextFocus, { kind: "directory" | "file" }> | null {
  if (focus?.kind === "directory" || focus?.kind === "file") return focus;
  if (memoryRoot === null) return null;
  if (focus?.kind === "memory_index") return { kind: "directory", root: "workspace", path: memoryRoot };
  if (focus?.kind === "memory") {
    const slash = focus.path.lastIndexOf("/");
    return { kind: "directory", root: "workspace", path: slash === -1 ? memoryRoot : `${memoryRoot}/${focus.path.slice(0, slash)}` };
  }
  return null;
}
