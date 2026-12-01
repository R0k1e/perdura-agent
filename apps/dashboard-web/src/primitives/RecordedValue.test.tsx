// @vitest-environment jsdom

import { act } from "react";
import { createRoot } from "react-dom/client";
import { expect, it } from "vitest";
import { RecordedValue } from "./RecordedValue";

it("renders empty recorded containers with their canonical syntax", async () => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  const container = document.createElement("div");
  const root = createRoot(container);

  await act(async () => root.render(<RecordedValue value={{ attachments: [], data: {} }} />));

  const values = [...container.querySelectorAll(".recorded-value")].map(
    (node) => node.textContent,
  );
  expect(values).toEqual(["[]", "{}"]);
  await act(async () => root.unmount());
});
