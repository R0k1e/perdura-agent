// @vitest-environment jsdom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, expect, it } from "vitest";
import type { DashboardHealthItemView } from "@/generated/ui/schemas";
import { t } from "@/infra/i18n/t";
import { HealthItemList } from "./HealthItemList";

const item = (message: string): DashboardHealthItemView => ({ id: "probe", title: "Probe", status: "failed", message, code: null, guide: "" });

async function render(message: string) {
  const container = document.createElement("div");
  document.body.append(container);
  const root = createRoot(container);
  await act(async () => root.render(<HealthItemList items={[item(message)]} />));
  return { container, unmount: async () => { await act(async () => root.unmount()); container.remove(); } };
}

beforeEach(() => { globalThis.IS_REACT_ACT_ENVIRONMENT = true; });
afterEach(() => { document.body.innerHTML = ""; });

it.each([
  ["a multi-line message", "first line of the failure\nsecond line\nthird line"],
  ["a single line longer than the limit", "x".repeat(400)],
])("folds %s behind a closed full-output disclosure holding all of it", async (_name, message) => {
  const { container, unmount } = await render(message);
  const output = container.querySelector<HTMLDetailsElement>(".health-item-output");
  expect(output).toBeInstanceOf(HTMLDetailsElement);
  expect(output?.open).toBe(false);
  expect(output?.querySelector("summary")?.textContent).toBe(t("primitives.healthOutput.fullOutput"));
  expect(output?.querySelector("pre")?.textContent).toBe(message);
  // One readable line stays outside the disclosure and is a prefix of the full text.
  const line = container.querySelector(".health-item > span");
  expect(line?.textContent).not.toBe("");
  expect(message.startsWith((line?.textContent ?? "").replace(/…$/u, ""))).toBe(true);
  expect(output?.contains(line ?? null)).toBe(false);
  await act(async () => output?.querySelector("summary")?.click());
  expect(output?.querySelector("pre")?.textContent).toBe(message);
  await unmount();
});

it("shows a short single-line message as it is, without a disclosure", async () => {
  const message = "The local runtime did not answer.";
  const { container, unmount } = await render(message);
  expect(container.querySelector(".health-item > span")?.textContent).toBe(message);
  expect(container.querySelectorAll("details")).toHaveLength(0);
  await unmount();
});
