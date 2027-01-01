// @vitest-environment jsdom
import { untilSettled } from "@/__tests__/observedUpdate";
import { getLocale, Locale, setLocale } from "@/infra/i18n/locale";
import { t } from "@/infra/i18n/t";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, expect, it, vi } from "vitest";

const served = vi.hoisted(() => ({ paths: [] as string[] }));
const ref = (request_id: string, purpose: string, turn: number) => ({ request_id, purpose, turn, model_id: "model", requested_at: 1793173200 });
const initialLocale = getLocale();
afterEach(() => {
  served.paths.length = 0;
  setLocale(initialLocale);
});

const repeated = [ref("cleanup", "maintenance", 1), ref("resend", "reply", 1), ref("original", "reply", 1)];
const sections = { system: 12, standing: 11, history: 10, tail: 9, current: 18, replay: 7, future: 6 };
vi.mock("@/app/useConnectionApi", () => ({ useConnectionApi: () => ({ api: { rootUrl: () => "", fetch: (input: string) => {
  served.paths.push(String(input));
  if (String(input).includes("/inferences/repeated/")) {
    const request = repeated.find(item => String(input).endsWith(`/${item.request_id}`));
    const body = request === undefined
      ? { context_id: "work", inference_id: "repeated", items: repeated, next_before: null }
      : { ...request, context_id: "work", inference_id: "repeated", sections, tools: [], inputs: [], guides: [], memory_hits: [], media: [], messages: [], kept_steps: [], leaving: [], unshown: [] };
    return Promise.resolve(Response.json(body));
  }
  const body = String(input).includes("/requests/")
    ? { ...ref("failed", "reply", 1), context_id: "work", inference_id: "run", tools: [], sections: { current: 18 }, inputs: [], guides: [], memory_hits: ["notes/quorum.md"], media: [{ resource_id: "image", filename: "quorum.png", media_type: "image/png" }], messages: [{ role: "user", content: "Compare both bills", tool_calls: [], tool_call_id: null }] }
    : { context_id: "work", inference_id: "run", items: [ref("failed", "reply", 1), ref("name", "naming", 0)], next_before: null };
  return Promise.resolve(new Response(JSON.stringify(body), { status: 200, headers: { "content-type": "application/json" } }));
} } }) }));
import { InferenceRequests } from "./InferenceRequests";

it("reads the requests of an Inference, and the content of the chosen one, only when asked", async () => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  const container = document.createElement("div"), root = createRoot(container);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const press = async (label: string) => {
    await act(async () => [...container.querySelectorAll("button")].find((button) => button.textContent === label)?.click());
  };
  await act(async () => root.render(<QueryClientProvider client={client}><InferenceRequests target={{ connectionId: "remote", contextId: "work", inferenceId: "run" }} /></QueryClientProvider>));
  expect(served.paths).toHaveLength(0);
  await press(t("workbench.codeRun.loadPrompt"));
  await untilSettled(client);
  expect(container.textContent).toContain(t("workbench.inferenceRequest.naming"));
  expect(container.textContent).not.toContain("Compare both bills");
  await press(t("workbench.inferenceRequest.turn", { number: 2 }));
  await untilSettled(client);
  expect(container.textContent).toContain("Compare both bills");
  expect(container.textContent).toContain(t("workbench.inferenceRequest.memory", { count: 1 }));
  expect([...container.querySelectorAll("button")].some(button => button.textContent?.includes("quorum.png"))).toBe(true);
  expect(served.paths).toHaveLength(2);
  await act(async () => root.unmount());
});

it.each([Locale.EN, Locale.ZH_CN])("distinguishes cleanup and repeated requests and translates known sections in %s", async (locale) => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  setLocale(locale);
  const container = document.createElement("div"), root = createRoot(container);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  try {
    await act(async () => root.render(<QueryClientProvider client={client}><InferenceRequests target={{ connectionId: "remote", contextId: "work", inferenceId: "repeated" }} /></QueryClientProvider>));
    await act(async () => container.querySelector("button")?.click());
    await untilSettled(client);
    const buttons = [...container.querySelectorAll<HTMLButtonElement>("button[aria-expanded]")];
    const labels = buttons.map(button => button.textContent);
    expect(new Set(labels).size).toBe(3);
    expect(labels[0]).toContain(locale === Locale.EN ? "cleanup" : "整理");
    expect(labels[1]).toContain(t("workbench.inferenceRequest.turn", { number: 2 }));
    await act(async () => buttons[1]?.click());
    await untilSettled(client);
    expect(served.paths.at(-1)).toMatch(/\/requests\/resend$/);
    const names = [...container.querySelectorAll("dt")].map(term => term.textContent);
    expect(names).toHaveLength(7);
    expect(names.at(-1)).toBe("future");
    expect(names.slice(0, 6).every(name => locale === Locale.EN ? /^[A-Z]/.test(name ?? "") : /[\u4e00-\u9fff]/.test(name ?? ""))).toBe(true);
    expect([...container.querySelectorAll("dd")].map(value => value.textContent)).toEqual(
      Object.values(sections).map(count => t("workbench.codeRun.characters", { count })),
    );
    await act(async () => buttons[2]?.click());
    await untilSettled(client);
    expect(served.paths.at(-1)).toMatch(/\/requests\/original$/);
  } finally {
    await act(async () => root.unmount());
    client.clear();
  }
});
