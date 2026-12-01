import { expect, it } from "vitest";
import { hostPathCandidates, insideContextPaths, relativizeMessageBody, type ResolvedHostPath } from "./hostPaths";
import { markdownSummary, plainMessagePreview } from "./MarkdownBlock";

const WORKSPACE = "/private/tmp/run/instance4/contexts/c1/workspace";
const link = (destination: string, root: ResolvedHostPath["root"], path: string): ResolvedHostPath => ({ destination, root, path });

it("finds absolute paths in prose once each, and never a URL, a fraction or a link destination", () => {
  const text = `Wrote ${WORKSPACE}/report.md, then ${WORKSPACE}/report.md again; see https://example.com/a/b, and/or 1/2 and [x](${WORKSPACE}/hidden.md).`;
  expect(hostPathCandidates(text)).toEqual([`${WORKSPACE}/report.md`]);
  expect(hostPathCandidates("Saved to C:\\data\\me\\out.txt.")).toEqual(["C:\\data\\me\\out.txt"]);
});

it("keeps only the paths the Host placed in the workspace or the Personal directory", () => {
  const places = insideContextPaths([link("/a/b", "workspace", "b"), link("/u/v", "user", "v"), link("/s/t", "agent", "t"), link("/o/p", null, "/o/p")]);
  expect([...places.keys()]).toEqual(["/a/b", "/u/v"]);
});

it("reads a message preview as plain words with the link text kept", () => {
  const preview = plainMessagePreview("## Done\n\n[framework-comparison.md](framework-comparison.md) **Path:** `reports/q3.md`\n\n- first\n- second\n\n```\ncode line\n```");
  expect(preview).not.toMatch(/[#*`[\]()]/u);
  expect(preview).toContain("framework-comparison.md");
  expect(preview).toContain("reports/q3.md");
  expect(preview).not.toContain("](");
  expect(preview.split(/\s+/u)).toEqual(expect.arrayContaining(["Done", "first", "second", "code"]));
});

it("shows an in-Context absolute path relative and leaves any other path as written", () => {
  const paths = new Map([[`${WORKSPACE}/reports/q3.md`, "reports/q3.md"]]);
  const preview = plainMessagePreview(`Saved ${WORKSPACE}/reports/q3.md and /etc/hosts/extra.txt`, paths);
  expect(preview).toContain("reports/q3.md");
  expect(preview).not.toContain(WORKSPACE);
  expect(preview).toContain("/etc/hosts/extra.txt");
});

it("keeps the document summary's own reading of code and paths", () => {
  expect(markdownSummary("# T\n\n```\nsecret\n```\n\nSee /var/data/file.csv")).not.toContain("secret");
  expect(markdownSummary("See /var/data/file.csv")).toBe("See file.csv");
});

it("turns a bare workspace path in prose into a link to that file, and in code or a link label into the relative text", () => {
  const resolved = new Map([
    [`${WORKSPACE}/a.md`, link(`${WORKSPACE}/a.md`, "workspace", "a.md")],
    [`${WORKSPACE}/b/c.md`, link(`${WORKSPACE}/b/c.md`, "workspace", "b/c.md")],
    ["/home/me/Personal/n.md", link("/home/me/Personal/n.md", "user", "n.md")],
  ]);
  const body = `See ${WORKSPACE}/a.md and \`${WORKSPACE}/b/c.md\` and [${WORKSPACE}/a.md](${WORKSPACE}/a.md) and /home/me/Personal/n.md and /elsewhere/x/y.md`;
  const shown = relativizeMessageBody(body, resolved);
  expect(shown).toContain("[a.md](a.md)");
  expect(shown).toContain("`b/c.md`");
  expect(shown).toContain(`[a.md](${WORKSPACE}/a.md)`);
  expect(shown).toContain(" n.md ");
  expect(shown).toContain("/elsewhere/x/y.md");
  expect(relativizeMessageBody(body, new Map())).toBe(body);
});
