import { describe, expect, it } from "vitest";
import { fileCodeView } from "./fileCodeView";

describe("file code view", () => {
  it.each([["hn_daily/briefs.json", "json"], ["run.PY", "python"], ["deploy.yml", "yaml"], ["app.config.toml", "ini"], ["main.ts", "typescript"], ["notes.md", "markdown"]])("reads %s as %s with numbers and wrap", (name, language) => {
    expect(fileCodeView(name)).toEqual({ language, lineNumbers: true, wrapToggle: true });
  });

  it("keeps an unknown kind as plain monospace with the same view", () => {
    expect(fileCodeView("data.bin")).toEqual({ language: undefined, lineNumbers: true, wrapToggle: true });
    expect(fileCodeView("Makefile").language).toBeUndefined();
  });
});
