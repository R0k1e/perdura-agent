import { CodeBlock } from "@/primitives/CodeBlock";
import { MarkdownBlock } from "@/primitives/MarkdownBlock";
import { fileCodeView } from "@/primitives/fileCodeView";
import { resolveRelativeFilePath } from "./fileLinks";

export function FileTextContent({ path, name, text, mediaType, onOpenFile, sourceView = false }: { path: string; name: string; text: string; mediaType?: string; onOpenFile?: (path: string) => void; sourceView?: boolean }) {
  const separator = path.lastIndexOf("/");
  const directory = separator === -1 ? "" : path.slice(0, separator);
  const markdown = name.toLowerCase().endsWith(".md") || mediaType?.split(";")[0] === "text/markdown";
  if (!markdown || sourceView) return <CodeBlock headerTools foldLong code={text} {...fileCodeView(name)} />;
  return <MarkdownBlock text={text} onInternalLink={onOpenFile === undefined ? undefined : (href) => onOpenFile(resolveRelativeFilePath(directory, href))} />;
}
