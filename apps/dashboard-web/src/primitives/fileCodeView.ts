import type { CodeLanguage } from "@/primitives/CodeBlock";

const LANGUAGE_BY_EXTENSION: Readonly<Record<string, CodeLanguage>> = {
  py: "python",
  json: "json",
  sh: "bash",
  bash: "bash",
  js: "javascript",
  mjs: "javascript",
  cjs: "javascript",
  jsx: "javascript",
  ts: "typescript",
  tsx: "typescript",
  yaml: "yaml",
  yml: "yaml",
  toml: "ini",
  ini: "ini",
  html: "xml",
  htm: "xml",
  xml: "xml",
  svg: "xml",
  css: "css",
  md: "markdown",
};

/**
 * The one place that decides how a file's text is shown as code: the highlighter language
 * its name implies (none for an unknown kind, which stays plain monospace), line numbers
 * and the wrap toggle, so a file view reads like the Step detail's code view everywhere.
 */
export function fileCodeView(fileName: string): { language: CodeLanguage | undefined; lineNumbers: true; wrapToggle: true } {
  const extension = fileName.split("/").at(-1)?.split(".").at(-1)?.toLowerCase();
  return { language: extension === undefined ? undefined : LANGUAGE_BY_EXTENSION[extension], lineNumbers: true, wrapToggle: true };
}
