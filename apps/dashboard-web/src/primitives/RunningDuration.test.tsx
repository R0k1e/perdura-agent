// @vitest-environment jsdom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { expect, it, vi } from "vitest";
import { untilObserved } from "@/__tests__/observedUpdate";
import { expectSharedSpan } from "@/__tests__/sharedDuration";
import { getLocale, Locale, setLocale } from "@/infra/i18n/locale";
import { RunningDuration } from "./RunningDuration";

it("advances cached server observations with monotonic time and updates only duration leaves", async () => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  vi.useFakeTimers();
  const receivedAt = Date.now();
  const container = document.createElement("div"); const root = createRoot(container);
  let renders = 0;
  function Page({ observedAt }: { observedAt: number }) {
    renders += 1;
    return <><RunningDuration startedAt={100} observedAt={observedAt} receivedAt={receivedAt} /><RunningDuration startedAt={10} observedAt={observedAt} receivedAt={receivedAt} /></>;
  }
  const seconds = () => [...container.querySelectorAll("time")].map((node) => node.getAttribute("dateTime"));
  try {
    await act(async () => vi.advanceTimersByTime(5000));
    await act(async () => root.render(<Page observedAt={110} />));
    expect(seconds()).toEqual(["PT15S", "PT105S"]);
    vi.setSystemTime(Date.now() + 86_400_000);
    await act(async () => vi.advanceTimersByTime(1000));
    expect(seconds()).toEqual(["PT16S", "PT106S"]);
    expect(renders).toBe(1);
  } finally { await act(async () => root.unmount()); vi.useRealTimers(); }
});

it.each([Locale.EN, Locale.ZH_CN])("reads a running counter in the shared span format of %s, under a second at first", async (locale) => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  const initial = getLocale();
  setLocale(locale);
  const receivedAt = Date.now();
  const container = document.createElement("div"); const root = createRoot(container);
  try {
    await act(async () => root.render(<><RunningDuration startedAt={100} observedAt={100.4} receivedAt={receivedAt} /><RunningDuration startedAt={100} observedAt={552} receivedAt={receivedAt} /></>));
    await vi.waitFor(() => expect(container.querySelectorAll("time")).toHaveLength(2), untilObserved);
    const [brief, long] = [...container.querySelectorAll("time")].map((node) => node.textContent ?? "");
    expectSharedSpan(brief ?? "", 0.4);
    expectSharedSpan(long ?? "", 452);
  } finally { await act(async () => root.unmount()); setLocale(initial); }
});
