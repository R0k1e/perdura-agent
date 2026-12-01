import { describe, expect, it } from "vitest";
import { messageFileDestinations } from "./messageReferences";

describe("what a message's links reference", () => {
  it("reads each linked file once, in reading order", () => {
    expect(messageFileDestinations("See [the report](out/report.md), [it again](out/report.md#top) and [notes](./notes.md).")).toEqual([
      "out/report.md",
      "./notes.md",
    ]);
  });

  it("leaves external links, mail, schemes, anchors and a bare mention alone", () => {
    expect(messageFileDestinations("[web](https://example.com) [mail](mailto:a@b.c) [other](result:ctx/msg) [top](#top) `out/report.md` out/report.md")).toEqual([]);
  });
});
