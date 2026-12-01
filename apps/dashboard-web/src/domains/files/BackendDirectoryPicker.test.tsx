// @vitest-environment jsdom
import { untilObserved } from "@/__tests__/observedUpdate";
import { createDashboardTestFetch } from "@/__tests__/dashboardTestFetch";
import { act } from "react";
import { createRoot } from "react-dom/client";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { expect, it, vi } from "vitest";
import { createApiClient } from "@/infra/platform/apiClient";
import { BackendDirectoryPicker } from "./BackendDirectoryPicker";

const typed = "/private/tmp/claude-501/workspace/project-with-a-long-name/src";

it("keeps every keystroke of fast typing without a render loop", async () => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  vi.spyOn(globalThis, "fetch").mockImplementation(createDashboardTestFetch(vi.fn<typeof globalThis.fetch>().mockImplementation(async () => Response.json({ current: "/private/tmp", parent: "/private", directories: [{ name: "claude-501", path: "/private/tmp/claude-501" }] }))));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const container = document.createElement("div"); document.body.append(container);
  const root = createRoot(container);
  const errors: unknown[] = [];
  const onError = (event: ErrorEvent) => { errors.push(event.error); event.preventDefault(); };
  window.addEventListener("error", onError);
  // React reports a render loop as an uncaught error; act-environment notices
  // about the trailing directory read are not what this test is about.
  const consoleError = vi.spyOn(console, "error").mockImplementation(() => undefined);
  try {
    await act(async () => root.render(<QueryClientProvider client={client}><BackendDirectoryPicker initialPath={null} open onSelectionChange={() => undefined} api={createApiClient("https://host")} connectionId="local" /></QueryClientProvider>));
    await vi.waitFor(async () => { await act(async () => undefined); expect(container.querySelector<HTMLInputElement>('input[role="combobox"]')?.value).toBe("/private/tmp"); }, untilObserved);
    const input = container.querySelector<HTMLInputElement>('input[role="combobox"]');
    if (input === null) throw new Error("Path field did not render");
    const setValue = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")?.set;
    // Each keystroke is its own discrete event, dispatched back to back as a
    // fast typist or an automation tool would, without yielding in between.
    globalThis.IS_REACT_ACT_ENVIRONMENT = false;
    for (let length = 1; length <= typed.length; length += 1) {
      setValue?.call(input, typed.slice(0, length));
      input.dispatchEvent(new Event("input", { bubbles: true }));
    }
    await vi.waitFor(() => expect(input.value).toBe(typed), untilObserved);
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    expect(errors).toEqual([]);
  } finally {
    window.removeEventListener("error", onError); consoleError.mockRestore();
    await act(async () => root.unmount()); container.remove(); client.clear(); vi.restoreAllMocks();
  }
});
