import { describe, expect, it } from "vitest";
import { boundedOccurrenceText } from "./EventFireRow";

// A webhook body and its headers are attacker-influenced external input, and a
// detail is the one place they are drawn. Opening a fire must not be a way to
// hand the browser an unbounded, unserializable, or ill-formed string.
describe("boundedOccurrenceText", () => {
  it("renders an ordinary record whole, as canonical JSON", () => {
    const bounded = boundedOccurrenceText({ state: "success", inferences: [1, 2] });
    expect(bounded?.truncated).toBe(false);
    expect(JSON.parse(bounded?.text ?? "")).toEqual({ state: "success", inferences: [1, 2] });
  });

  it("cuts an enormous payload to the budget and marks the omission on the text itself", () => {
    const enormous = { body: "x".repeat(5_000_000) };
    const bounded = boundedOccurrenceText(enormous);
    expect(bounded?.truncated).toBe(true);
    // Bounded, with the marker's own length the only thing past the budget.
    expect(bounded?.text.length).toBeLessThan(20_200);
    expect(bounded?.text).toContain("more characters recorded and not shown");
    // A cut object is deliberately not parseable: a truncated record dressed up
    // as a whole one is the more dangerous of the two, so the omission travels
    // with the text rather than beside it.
    expect(() => JSON.parse(bounded?.text ?? "")).toThrow();
  });

  it("states that a record it cannot serialize has no text, rather than throwing out of render", () => {
    const cyclic: Record<string, unknown> = {};
    cyclic.self = cyclic;
    expect(boundedOccurrenceText(cyclic)).toBeNull();
    // `JSON.stringify(undefined)` is `undefined`, not a string. Same statement.
    expect(boundedOccurrenceText(undefined)).toBeNull();
  });

  // The value arrived as parsed JSON, so it is already a JavaScript string:
  // bytes that were not valid UTF-8 never became one. What can survive that far
  // is a lone surrogate, and well-formed `JSON.stringify` (ES2019) escapes it
  // instead of emitting an unpaired code unit into the DOM.
  it("escapes a lone surrogate rather than emitting it", () => {
    const bounded = boundedOccurrenceText({ body: "ok\uD800" });
    expect(bounded?.text).toContain("\\ud800");
    expect(bounded?.text).not.toContain("\uD800");
  });

  // Escaping of the text itself is structural, not a rule this function keeps:
  // the result goes to `CodeBlock`, which renders React text nodes. Markup in a
  // payload is therefore inert, and this states it where a future change to the
  // renderer would have to notice.
  it("passes markup through as text for the renderer to escape, altering nothing", () => {
    const bounded = boundedOccurrenceText({ body: "<script>alert(1)</script>" });
    expect(JSON.parse(bounded?.text ?? "")).toEqual({ body: "<script>alert(1)</script>" });
  });
});
