import { describe, expect, it } from "vitest";
import { formattedJsonList, submissionFields } from "./submissionFields";

describe("submissionFields", () => {
  it("names the fields of a JSON object, fenced or not", () => {
    const fields = [{ name: "data_rows", value: "3", structured: false }, { name: "path", value: "work/export.csv", structured: false }];
    expect(submissionFields('{"data_rows": 3, "path": "work/export.csv"}')).toEqual(fields);
    expect(submissionFields('```json\n{"data_rows": 3, "path": "work/export.csv"}\n```')).toEqual(fields);
  });

  it("keeps nested values whole and marks them as structured", () => {
    expect(submissionFields('{"errors": {"svc-3": 1295}}')).toEqual([{ name: "errors", value: '{\n  "svc-3": 1295\n}', structured: true }]);
  });

  it.each(["# Report\n\nParsed 3 rows.", "{not json}", "{}", "[1, 2]", "42"])("reads %j as a document", text => {
    expect(submissionFields(text)).toBeNull();
  });

  it("formats a JSON list without inventing names", () => {
    expect(formattedJsonList("[1, 2]")).toBe("[\n  1,\n  2\n]");
    expect(formattedJsonList('{"a": 1}')).toBeNull();
    expect(formattedJsonList("Report")).toBeNull();
  });
});
