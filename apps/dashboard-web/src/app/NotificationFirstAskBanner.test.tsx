// @vitest-environment jsdom
import { untilObserved } from "@/__tests__/observedUpdate";
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { t } from "@/infra/i18n/t";
import { NotificationFirstAskBanner } from "./NotificationFirstAskBanner";
import { NOTIFICATION_FIRST_ASK_STORAGE_KEY, requestNotificationFirstAsk } from "./notificationFirstAsk";

vi.mock("./providers", () => ({ useAppServices: () => ({ runtime: { mode: "web-browser" } }) }));

const requestPermission = vi.fn<() => Promise<NotificationPermission>>();
let permission: NotificationPermission = "default";

beforeEach(() => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  permission = "default";
  requestPermission.mockReset();
  const stub = Object.defineProperty(function Notification() {}, "permission", { get: () => permission });
  vi.stubGlobal("Notification", Object.assign(stub, {
    requestPermission: async () => { permission = await requestPermission(); return permission; },
  }));
});

afterEach(() => {
  window.localStorage.clear();
  document.body.innerHTML = "";
  vi.unstubAllGlobals();
});

async function mount() {
  const container = document.createElement("div");
  document.body.appendChild(container);
  const root = createRoot(container);
  await act(async () => root.render(<NotificationFirstAskBanner />));
  return { container, unmount: () => act(async () => root.unmount()) };
}
const buttons = (container: HTMLElement) => [...container.querySelectorAll<HTMLButtonElement>(".notification-first-ask button")];

it("stays hidden until a purpose appears, then asks once with Enable and No thanks", async () => {
  const { container, unmount } = await mount();
  expect(container.querySelector(".notification-first-ask")).toBeNull();
  await act(async () => { requestNotificationFirstAsk(); });
  await act(async () => { await vi.waitFor(() => expect(container.querySelector('.notification-first-ask[role="region"]')).not.toBeNull(), untilObserved); });
  expect(buttons(container).map((button) => button.textContent)).toEqual([t("app.notificationFirstAsk.enable"), t("app.notificationFirstAsk.decline")]);

  await act(async () => buttons(container)[1]?.click());
  expect(container.querySelector(".notification-first-ask")).toBeNull();
  expect(window.localStorage.getItem(NOTIFICATION_FIRST_ASK_STORAGE_KEY)).toBe("declined");
  // A declined device is never asked again.
  await act(async () => { requestNotificationFirstAsk(); });
  expect(container.querySelector(".notification-first-ask")).toBeNull();
  expect(requestPermission).not.toHaveBeenCalled();
  await unmount();
});

it("asks the browser on Enable and says where to allow a blocked permission", async () => {
  requestPermission.mockResolvedValue("denied");
  const { container, unmount } = await mount();
  await act(async () => { requestNotificationFirstAsk(); });
  await act(async () => { await vi.waitFor(() => expect(buttons(container)).toHaveLength(2), untilObserved); });
  await act(async () => buttons(container)[0]?.click());
  expect(requestPermission).toHaveBeenCalledTimes(1);
  const outcome = container.querySelector('.notification-first-ask[role="status"]');
  expect(outcome?.querySelector("button")?.getAttribute("aria-label")).toBe(t("app.notificationFirstAsk.close"));
  expect(window.localStorage.getItem(NOTIFICATION_FIRST_ASK_STORAGE_KEY)).toBe("enabled");
  await act(async () => outcome?.querySelector("button")?.click());
  expect(container.querySelector(".notification-first-ask")).toBeNull();
  await unmount();
});

it("does not ask a browser that already answered the permission", async () => {
  permission = "granted";
  const { container, unmount } = await mount();
  await act(async () => { requestNotificationFirstAsk(); });
  await act(async () => { await Promise.resolve(); });
  expect(container.querySelector(".notification-first-ask")).toBeNull();
  await unmount();
});

it("shows the permission request in progress and can be dismissed after a browser returns no choice", async () => {
  let settle: (value: NotificationPermission) => void = () => {};
  requestPermission.mockReturnValue(new Promise(resolve => { settle = resolve; }));
  const { container, unmount } = await mount();
  await act(async () => { requestNotificationFirstAsk(); });
  await act(async () => { await vi.waitFor(() => expect(buttons(container)).toHaveLength(2), untilObserved); });
  await act(async () => buttons(container)[0]?.click());
  const status = () => container.querySelector('.notification-first-ask[role="status"]');
  expect(status()).not.toBeNull();
  expect(buttons(container)).toHaveLength(0);
  expect(window.localStorage.getItem(NOTIFICATION_FIRST_ASK_STORAGE_KEY)).toBeNull();

  await act(async () => settle("default"));
  expect(status()).not.toBeNull();
  expect(buttons(container)).toHaveLength(1);
  expect(window.localStorage.getItem(NOTIFICATION_FIRST_ASK_STORAGE_KEY)).toBe("enabled");
  await act(async () => buttons(container)[0]?.click());
  expect(container.querySelector(".notification-first-ask")).toBeNull();
  await unmount();
});
