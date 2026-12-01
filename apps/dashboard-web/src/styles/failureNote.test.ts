import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";
import { FailureNote } from "@/infra/platform/failurePresentation";
import { ConnectionError } from "@/infra/platform/apiClient";
import { useStyledPage } from "./testUtils";

describe("failure-note layout", () => {
  const render = useStyledPage();

  it("wraps long contextual identifiers inside narrow surfaces", async () => {
    const context = "identifier".repeat(30);
    const page = await render({
      markup: renderToStaticMarkup(createElement(FailureNote, { context, failure: new Error("Request failed") })),
      viewport: { width: 390, height: 844 },
    });

    const contextFits = await page.getByText(context).evaluate(element => element.scrollWidth <= element.clientWidth);
    expect(contextFits).toBe(true);
  });

  it("keeps the backend evidence selectable inside a narrow surface", async () => {
    const origin = "https://host.example";
    const endpoint = origin + "/ui-api/v1/auth/session";
    const failure = new ConnectionError(origin, endpoint, { kind: "no-response", budgetSeconds: 30 }, new DOMException("Timed out", "TimeoutError"));
    const page = await render({
      markup: renderToStaticMarkup(createElement(FailureNote, { failure })),
      viewport: { width: 390, height: 844 },
    });
    await page.locator("summary").click();

    const selection = await page.getByText(endpoint).evaluate(element => getComputedStyle(element).userSelect);
    expect(selection).toBe("text");
  });
});
