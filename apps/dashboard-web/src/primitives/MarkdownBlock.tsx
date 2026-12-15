import { isValidElement, useState, type AnchorHTMLAttributes, type MouseEvent, type ReactNode } from "react";
import { Fragment, jsx, jsxs } from "react/jsx-runtime";
import { unified } from "unified";
import remarkParse from "remark-parse";
import remarkFrontmatter from "remark-frontmatter";
import remarkBreaks from "remark-breaks";
import remarkGfm from "remark-gfm";
import remarkRehype from "remark-rehype";
import { toJsxRuntime } from "hast-util-to-jsx-runtime";
import { Button } from "@/primitives/Button";
import { DialogHeaderTool } from "@/primitives/dialog/DialogHeaderTools";
import { fileCodeView } from "@/primitives/fileCodeView";
import { CodeBlock } from "@/primitives/CodeBlock";
import { t } from "@/infra/i18n/t";
import { replaceHostPaths } from "@/primitives/hostPaths";

// Front matter is parsed, not rendered. Without this, CommonMark reads a
// document opening with `---\nname: x\n---` as a thematic break followed by a
// setext heading, so a Skill's metadata renders larger than its actual title.
// `remark-rehype` has no handler for the resulting `yaml` node, so recognising
// it is the same as dropping it — the metadata belongs to the manifest, and the
// surfaces that need it read it from there.
//
// `remark-gfm` is on every processor, not only the one behind chat: skill docs
// (PluginPackageFileTree), Files previews and the Data Plane card all render
// author-written Markdown that legitimately uses GFM tables, task lists,
// strikethrough and autolinks — CommonMark alone renders a pipe table as one
// literal-text paragraph. GFM's own extension surface (tables, `~~del~~`, task
// lists, autolinks) is pure additional syntax recognition; it does not parse
// or emit raw HTML, so it carries none of `rehype-raw`'s trust implications.
//
// A GFM task list's own `mdast-util-to-hast` conversion — not any composition
// in this file — is what puts `contains-task-list` on the enclosing `ul`/`ol`
// and `task-list-item` on each `li`; `.markdown-block ul.contains-task-list`
// and `.markdown-block li.task-list-item` in primitives.css style exactly
// those two fixed class names.
const markdownProcessor = unified()
  .use(remarkParse)
  .use(remarkFrontmatter, ["yaml"])
  .use(remarkGfm)
  .use(remarkRehype);

// A written document folds a single newline into a space, because its author
// wrapped a paragraph to a column width. A typed message does not: its author
// pressed Enter, and CommonMark would silently join the two lines. The two
// readings cannot both be applied to one processor, so the caller states which
// one its text was written under.
//
// The `html` handler is the same distinction applied to angle brackets. A document
// author who writes a tag means markup, and dropping an unsupported one loses only
// markup. A message author writing `<step>` means those characters, and the block
// rule would take the whole paragraph with it — the surrounding prose included. So
// a message's markup is delivered as the text it literally is, which is also what
// makes it inert: a text node is escaped on render, never interpreted.
const messageProcessor = unified()
  .use(remarkParse)
  .use(remarkFrontmatter, ["yaml"])
  .use(remarkBreaks)
  .use(remarkGfm)
  .use(remarkRehype, {
    handlers: {
      html: (_state, node) => ({ type: "text", value: node.value }),
    },
  });

// A link is internal when it names no scheme (`concept/foo.md`, `../bar.md`) — the same
// criterion `remark`'s own AST leaves for us to apply, since it does not classify links.
function isInternalHref(href: string): boolean {
  return !href.includes("://");
}

/**
 * A caller's own reading of a link, taken before the internal and external
 * branches: a function the click runs instead of following the href, `"text"`
 * to render the link's words without a link, or undefined to leave the link to
 * those branches.
 */
export type MarkdownLinkRoute = (() => void) | "text" | undefined;

function renderLink(
  { href, children, ...rest }: AnchorHTMLAttributes<HTMLAnchorElement>,
  onInternalLink: ((href: string) => void) | undefined,
  internalLinkEnabled: ((href: string) => boolean) | undefined,
  routeLink: ((href: string) => MarkdownLinkRoute) | undefined,
): ReactNode {
  // A same-document anchor is neither a navigable path nor an external link — leave
  // it to the browser's native in-page scroll instead of routing it through either
  // branch below (interception would mangle it into a path; target="_blank" would
  // pointlessly open a new tab to jump nowhere new).
  if (href !== undefined && href.startsWith("#")) {
    return (
      <a {...rest} href={href}>
        {children}
      </a>
    );
  }
  const route = href === undefined ? undefined : routeLink?.(href);
  if (route === "text") return <span>{children}</span>;
  if (route !== undefined) {
    return (
      <a
        {...rest}
        href={href}
        onClick={(event: MouseEvent<HTMLAnchorElement>) => {
          event.preventDefault();
          route();
        }}
      >
        {children}
      </a>
    );
  }
  if (href !== undefined && isInternalHref(href) && internalLinkEnabled?.(href) === false) return <span>{children}</span>;
  if (href !== undefined && onInternalLink !== undefined && isInternalHref(href)) {
    return (
      <a
        {...rest}
        href={href}
        onClick={(event: MouseEvent<HTMLAnchorElement>) => {
          event.preventDefault();
          onInternalLink(href);
        }}
      >
        {children}
      </a>
    );
  }
  return (
    <a
      {...rest}
      href={href}
      target="_blank"
      rel="noreferrer noopener"
    >
      {children}
    </a>
  );
}

function renderMarkdownCode(children: ReactNode): ReactNode {
  if (
    !isValidElement<{ children?: ReactNode; className?: string }>(children)
    || children.type !== "code"
    || typeof children.props.children !== "string"
  ) {
    return <pre>{children}</pre>;
  }
  const language = /(?:^|\s)language-([^\s]+)/.exec(children.props.className ?? "")?.[1];
  return <CodeBlock code={children.props.children} language={language} wrapToggle foldLong />;
}

// Single authority for Markdown display: parses to a hast tree via the same
// remark/rehype pipeline `CodeBlock` uses for syntax highlighting (parse → HAST →
// `toJsxRuntime`), so the two primitives share one rendering strategy instead of this
// one pulling in a second, react-markdown-shaped dependency. Reused verbatim by both
// the Files center view and the Memory Index Data Plane card — the two are not
// rendered differently, so authoring them once here is the shared source of truth.
export function MarkdownBlock({
  className,
  text,
  onInternalLink,
  internalLinkEnabled,
  routeLink,
  authoring = "document",
  sourceToggle = false,
  sourceOnly = false,
}: {
  className?: string;
  text: string;
  // Receives the link's href exactly as written in the Markdown source (a relative
  // path, not a resolved job path) whenever it names no scheme. Resolving it against
  // the caller's own notion of "current directory" is the caller's responsibility —
  // this primitive has no notion of where the Markdown text came from.
  onInternalLink?: (href: string) => void;
  internalLinkEnabled?: (href: string) => boolean;
  // Reads a link before the internal and external branches; see MarkdownLinkRoute.
  routeLink?: (href: string) => MarkdownLinkRoute;
  // How the text's own newlines are to be read: "document" applies CommonMark's
  // paragraph folding, "message" keeps a typed line break as a break.
  authoring?: "document" | "message";
  // Offers a rendered/source switch for this block. Off by default, so a chat
  // bubble — which never opts in — carries none. Source mode shows `text`
  // exactly as given, through CodeBlock, with no Markdown processing at all.
  sourceToggle?: boolean;
  // Renders permanently in source mode with no toggle at all — not a toggle
  // defaulted to source, an absent control, because reading this text
  // "rendered" was never a real choice for it: it is a recorded verbatim
  // section, and switching it through a Markdown parser is a second, lossy
  // presentation of that same record. Wins over `sourceToggle` when both
  // are given.
  sourceOnly?: boolean;
}) {
  const [showSource, setShowSource] = useState(false);
  const isSourceView = sourceOnly || (sourceToggle && showSource);
  const showToggle = sourceToggle && !sourceOnly;
  const processor = authoring === "message" ? messageProcessor : markdownProcessor;
  const renderedContent = isSourceView
    ? null
    : toJsxRuntime(processor.runSync(processor.parse(text)), {
        Fragment,
        jsx,
        jsxs,
        components: {
          a: (props) => renderLink(props, onInternalLink, internalLinkEnabled, routeLink),
          pre: ({ children }) => renderMarkdownCode(children),
          // The wrapper owns the overflow, so the table itself can fill the measure.
          table: (props) => <div className="markdown-table"><table {...props} /></div>,
        },
      });

  return (
    <div className={`markdown-block${className ? ` ${className}` : ""}`}>
      {showToggle ? (
        <DialogHeaderTool>
          <Button
            aria-pressed={showSource}
            className="markdown-block-source-toggle"
            onClick={() => setShowSource((current) => !current)}
            size="sm"
            variant="chip"
          >
            {showSource
              ? t("primitives.markdownBlock.viewRenderedButton")
              : t("primitives.markdownBlock.viewSourceButton")}
          </Button>
        </DialogHeaderTool>
      ) : null}
      {isSourceView ? <CodeBlock code={text} {...fileCodeView("source.md")} foldLong /> : renderedContent}
    </div>
  );
}

/** Every link destination a message's text writes, in reading order, once each. */
export function markdownLinkDestinations(source: string): readonly string[] {
  type Node = { type: string; url?: string; children?: readonly Node[] };
  const destinations = new Set<string>();
  function visit(node: Node): void {
    if (node.type === "link" && node.url !== undefined) destinations.add(node.url);
    node.children?.forEach(visit);
  }
  visit(messageProcessor.parse(source));
  return [...destinations];
}

type PlainNode = { type: string; value?: string; alt?: string | null; children?: readonly PlainNode[] };

const BLOCK_JOINS = ["root", "list", "listItem", "blockquote"];

/**
 * Markdown read as the plain words it carries: a link keeps its text and loses
 * its destination, and headings, emphasis, fences and list markers are gone.
 * `document` drops code and tables and shortens any absolute path to its file
 * name; `message` keeps what the author typed, rewrites the absolute paths in
 * `paths` and leaves every other path as written.
 */
function plainText(source: string, reading: "document" | "message", limit: number | null, paths: ReadonlyMap<string, string>): string {
  const message = reading === "message";
  const tree = (message ? messageProcessor : markdownProcessor).parse(source.slice(0, 4000));
  const joins = message ? [...BLOCK_JOINS, "table", "tableRow", "tableCell"] : BLOCK_JOINS;
  function text(node: PlainNode): string {
    if (node.type === "yaml" || (!message && ["code", "table", "html"].includes(node.type))) return "";
    if (node.type === "image") return node.alt ?? "";
    if (node.value !== undefined) {
      if (node.type !== "text") return replaceHostPaths(node.value, paths);
      const flat = replaceHostPaths(node.value.replace(/\s+/g, " "), paths);
      if (message) return flat;
      return flat.replace(/(^|[\s(])((?:[A-Za-z]:[\\/]|\/(?!\/))[^\s<>"()]+)(?=$|[\s)])/g, (_match, prefix: string, path: string) => {
        const name = path.split(/[\\/]/).at(-1) ?? path;
        return `${prefix}${name}`;
      });
    }
    return (node.children ?? []).map(text).join(joins.includes(node.type) ? " " : "");
  }
  const plain = (message ? text(tree).replace(/\s+/g, " ") : text(tree)).trim();
  return limit === null || plain.length <= limit ? plain : `${plain.slice(0, limit - 1).trimEnd()}…`;
}

/** A bounded plain-text excerpt of a document, with details left to its reader. */
export function markdownSummary(source: string): string {
  return plainText(source, "document", 160, new Map());
}

/**
 * A one-line preview of an Agent's message as plain text. `paths` maps an
 * absolute path the message writes to the path it has inside the viewed
 * Context; a path outside the Context stays as written.
 */
export function plainMessagePreview(source: string, paths: ReadonlyMap<string, string> = new Map()): string {
  return plainText(source, "message", null, paths);
}
