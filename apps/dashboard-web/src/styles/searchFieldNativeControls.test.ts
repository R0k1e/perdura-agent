import { readFileSync } from "node:fs";
import { describe, expect, it } from "vitest";

const primitiveStyles = readFileSync(new URL("./components/primitives.css", import.meta.url), "utf8");

function ruleBody(pattern: RegExp): string {
  return primitiveStyles.match(pattern)?.groups?.body ?? "";
}

// SearchField (primitives/SearchField.tsx) keeps `type="search"` for its
// platform semantics (search role, mobile "search" IME action) but draws its
// own clear affordance once a caller opts into `onClear`. Chromium and WebKit
// both paint a native cancel icon inside a populated `type="search"` input
// regardless of any custom clear button drawn beside it, so without
// suppressing the UA icon a caller that opts in gets two. `-webkit-appearance`
// on the UA shadow pseudo-element is the standard way to remove it; it cannot
// be asserted through a rendered computed style because that pseudo-element
// is not addressable through `getComputedStyle` the way an author pseudo-
// element (`::before`) is, even in a real engine — so this is a declaration
// check on the shipped stylesheet rather than a rendered one.
describe("search field native control suppression", () => {
  it("suppresses the WebKit/Blink native cancel icon and decoration on every search input", () => {
    const cancelButtonBody = ruleBody(
      /input\[type="search"\]::-webkit-search-cancel-button[^{}]*\{(?<body>[^}]*)\}/s,
    );
    const decorationBody = ruleBody(
      /input\[type="search"\]::-webkit-search-decoration[^{}]*\{(?<body>[^}]*)\}/s,
    );

    for (const body of [cancelButtonBody, decorationBody]) {
      expect(body).toContain("-webkit-appearance: none");
      expect(body).toContain("appearance: none");
    }
  });

  // The suppression has to reach every `.search-field` input, not just the
  // default variant — `.search-field--rail` restyles the same input for the
  // sidebar and must not fall outside a rule scoped only to the base variant.
  it("scopes the suppression to the input element rather than a single search-field variant", () => {
    const cancelButtonRule = primitiveStyles.match(
      /(?<selector>[^{}]*input\[type="search"\]::-webkit-search-cancel-button[^{}]*)\{/,
    )?.groups?.selector;

    expect(cancelButtonRule).toBeDefined();
    expect(cancelButtonRule).not.toMatch(/\.search-field--rail/);
  });
});
