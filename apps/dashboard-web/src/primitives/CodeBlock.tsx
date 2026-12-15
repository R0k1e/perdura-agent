import { Row } from "@/primitives/StyleUtilities";
import { CopySimple, TextAlignLeft } from "@phosphor-icons/react";
import { useEffect, useId, useRef, useState, useSyncExternalStore, type ReactNode } from "react";
import { Fragment, jsx, jsxs } from "react/jsx-runtime";
import { createLowlight } from "lowlight";
import python from "highlight.js/lib/languages/python";
import json from "highlight.js/lib/languages/json";
import bash from "highlight.js/lib/languages/bash";
import css from "highlight.js/lib/languages/css";
import ini from "highlight.js/lib/languages/ini";
import javascript from "highlight.js/lib/languages/javascript";
import markdown from "highlight.js/lib/languages/markdown";
import typescript from "highlight.js/lib/languages/typescript";
import xml from "highlight.js/lib/languages/xml";
import yaml from "highlight.js/lib/languages/yaml";
import { toJsxRuntime } from "hast-util-to-jsx-runtime";
import { PreviewCopyMenu } from "@/primitives/dialog/PreviewCopyMenu";
import { DialogHeaderTool } from "@/primitives/dialog/DialogHeaderTools";
import { Button } from "@/primitives/Button";
import { getCodeWrap, setCodeWrap, subscribeCodeWrap } from "@/primitives/codeWrapPreference";
import { useCopyToClipboard } from "@/primitives/useCopyToClipboard";
import { t } from "@/infra/i18n/t";
import { hint } from "@/primitives/tooltip";

// The languages the dashboard highlights, keyed by their highlight.js name. A code
// block whose language is absent or unregistered renders as plain monospace text.
export type CodeLanguage = "python" | "json" | "bash" | "css" | "ini" | "javascript" | "markdown" | "typescript" | "xml" | "yaml";

const lowlight = createLowlight({ python, json, bash, css, ini, javascript, markdown, typescript, xml, yaml });

function highlightedNodes(code: string, language: string | undefined): ReactNode {
  if (language === undefined || !lowlight.registered(language)) {
    return code;
  }
  const tree = lowlight.highlight(language, code);
  return toJsxRuntime(tree, { Fragment, jsx, jsxs });
}

// Single authority for multi-line code / structured-payload display: a bordered,
// horizontally scrollable block with lightweight syntax highlighting and a copy
// affordance. Highlighting is presentational only — the copied text is always the
// exact original `code`, never the highlight markup.
export function CodeBlock({
  code,
  executedLineCount,
  highlightedLine,
  language,
  lineNumbers = false,
  headerTools = false,
  wrapToggle = false,
  foldLong = false,
}: {
  code: string;
  /**
   * One line a reader located from elsewhere, marked `is-highlighted` and
   * scrolled into view. `null`/`undefined` marks nothing.
   */
  highlightedLine?: number | null;
  /**
   * How many lines ran to completion before a raise. The raising line is one
   * further and is marked `is-raised`; every line below it never started and is
   * marked `is-unrun`. `null`/`undefined` marks nothing.
   */
  executedLineCount?: number | null;
  language?: string;
  /** Numbers each line from one. The numbers are drawn, so a copy stays the exact source. */
  lineNumbers?: boolean;
  headerTools?: boolean;
  /**
   * Gives the block a toolbar with a word wrap toggle, also bound to Alt+Z. Code
   * stays one source line per row until a reader asks otherwise, and a wrapped
   * line keeps one number on its first row.
   */
  wrapToggle?: boolean;
  /** Starts with a bounded preview and offers expansion when it overflows. */
  foldLong?: boolean;
}) {
  const { copied, copy } = useCopyToClipboard();
  const preRef = useRef<HTMLPreElement | null>(null);
  const preId = useId();
  const [expanded, setExpanded] = useState(false);
  const [overflows, setOverflows] = useState(false);
  const folded = foldLong && !expanded;
  const toolbar = wrapToggle || foldLong;
  const hasBoundary = executedLineCount !== null && executedLineCount !== undefined;
  const reachedLine = hasBoundary ? executedLineCount + 1 : null;
  const located = highlightedLine ?? null;
  const perLine = hasBoundary || lineNumbers || located !== null;
  useEffect(() => {
    if (located === null) return;
    preRef.current?.querySelector(`[data-code-line="${located}"]`)?.scrollIntoView?.({ block: "nearest" });
  }, [located]);
  const wrap = useSyncExternalStore(subscribeCodeWrap, getCodeWrap, () => false) && wrapToggle;
  useEffect(() => {
    if (!wrapToggle) return undefined;
    const keydown = (event: KeyboardEvent) => {
      // `code`, because Option+Z on a Mac types a character rather than a Z.
      if (!event.altKey || event.code !== "KeyZ" || event.ctrlKey || event.metaKey || event.shiftKey || event.defaultPrevented) return;
      event.preventDefault();
      setCodeWrap(!getCodeWrap());
    };
    document.addEventListener("keydown", keydown);
    return () => document.removeEventListener("keydown", keydown);
  }, [wrapToggle]);
  useEffect(() => {
    const pre = preRef.current;
    if (!folded || pre === null) return;
    const source = pre.firstElementChild;
    if (source === null) return;
    const measure = () => setOverflows(pre.scrollHeight > pre.clientHeight + 1);
    measure();
    if (typeof ResizeObserver === "undefined") return;
    const observer = new ResizeObserver(measure);
    observer.observe(pre);
    observer.observe(source);
    return () => observer.disconnect();
  }, [code, folded, wrap]);

  const copyButton = (
    <Button
      aria-label={t("primitives.codeBlock.copyButton")}
      className={`code-block-copy${copied ? " is-copied" : ""}`}
      onClick={() => copy(code)}
      {...hint(t("primitives.codeBlock.copyButton"))}
      variant="row"
    >
      <CopySimple size={15} />
    </Button>
  );
  const classes = ["code-block", headerTools ? "code-block--document" : null, lineNumbers ? "code-block--numbered" : null, toolbar ? "code-block--toolbar" : null, wrap ? "is-wrapped" : null, folded ? "is-folded" : null]
    .filter((value): value is string => value !== null)
    .join(" ");

  const wrapButton = <Button
    aria-label={t("primitives.codeBlock.wrapToggle")}
    aria-pressed={wrap}
    className="code-block-wrap"
    onClick={() => setCodeWrap(!wrap)}
    {...hint(t("primitives.codeBlock.wrapToggle"))}
    variant={headerTools ? "icon" : "row"}
  >
    <TextAlignLeft size={15} />
  </Button>;

  const foldButton = foldLong && (expanded || overflows) ? (
    <Button
      aria-controls={preId}
      aria-expanded={expanded}
      onClick={() => setExpanded(current => !current)}
      size="sm"
      variant="link"
    >
      {t(expanded ? "primitives.clampedBlock.showLess" : "primitives.clampedBlock.showAll")}
    </Button>
  ) : null;

  return (
    <div className={classes}>
      {headerTools ? <DialogHeaderTool>
        <Row className="code-block-document-tools">{foldButton}{wrapToggle ? wrapButton : null}<PreviewCopyMenu text={code} label={t("primitives.codeBlock.copyButton")} /></Row>
      </DialogHeaderTool> : toolbar ? <Row gap="tight" justify="end" className="code-block-toolbar">{foldButton}{wrapToggle ? wrapButton : null}{copyButton}</Row> : copyButton}
      <pre className="code-block-pre" id={preId} ref={preRef}>
        <code>
          {!perLine
            ? highlightedNodes(code, language)
            : code.match(/[^\n]*\n|[^\n]+$/g)?.map((line, index) => {
                const lineNumber = index + 1;
                const hasNewline = line.endsWith("\n");
                const sourceLine = hasNewline ? line.slice(0, -1) : line;
                const isRaised = reachedLine !== null && lineNumber === reachedLine;
                const isUnrun = reachedLine !== null && lineNumber > reachedLine;
                const isHighlighted = lineNumber === located;
                const classes = [
                  "code-block-line",
                  isRaised ? "is-raised" : null,
                  isUnrun ? "is-unrun" : null,
                  isHighlighted ? "is-highlighted" : null,
                ]
                  .filter((value): value is string => value !== null)
                  .join(" ");
                return (
                  <span
                    className={classes}
                    data-code-line={lineNumber}
                    key={lineNumber}
                  >
                    {lineNumbers
                      ? <span className="code-block-source-line">{highlightedNodes(sourceLine, language)}{hasNewline ? "\n" : null}</span>
                      : <>{highlightedNodes(sourceLine, language)}{hasNewline ? "\n" : null}</>}
                  </span>
                );
              })}
        </code>
      </pre>
    </div>
  );
}
