// @vitest-environment jsdom

import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { DashboardIMPresenceViewOutput } from "@/generated/ui/schemas";
import { Locale, setLocale } from "@/infra/i18n/locale";
import { PluginIMPresenceCard } from "./PluginIMPresenceCard";

vi.mock("qrcode", () => ({
  default: { toDataURL: async (text: string) => `data:image/png;base64,${btoa(text)}` },
  toDataURL: async (text: string) => `data:image/png;base64,${btoa(text)}`,
}));

const OPEN_URL = "https://applink.feishu.cn/client/bot/open?appId=cli_app";

function presence(update: Partial<DashboardIMPresenceViewOutput>): DashboardIMPresenceViewOutput {
  return {
    platform: "feishu",
    name: "work",
    owner_scope: "context",
    owner_id: "context-1",
    bot_name: "Work assistant",
    bot_avatar_url: "",
    app_id: "cli_app",
    open_url: OPEN_URL,
    awaiting_first_message: true,
    last_received_at: null,
    last_drop_reason: "",
    last_dropped_at: null,
    refusal: "",
    ...update,
  };
}

async function render(view: DashboardIMPresenceViewOutput) {
  const container = document.createElement("div");
  document.body.append(container);
  const root = createRoot(container);
  await act(async () => root.render(<PluginIMPresenceCard presence={view} />));
  await act(async () => {
    await Promise.resolve();
  });
  return { container, unmount: async () => { await act(async () => root.unmount()); container.remove(); } };
}

describe("PluginIMPresenceCard", () => {
  afterEach(() => setLocale(Locale.EN));

  it("offers the bot's own chat and its QR while a first message is needed", async () => {
    const { container, unmount } = await render(presence({}));

    expect(container.querySelector("a")?.getAttribute("href")).toBe(OPEN_URL);
    expect(container.querySelector(".plugin-im-presence-open img")?.getAttribute("src")).toContain("data:image/png");
    expect(container.textContent).toContain("Work assistant");
    expect(container.textContent).toContain("cli_app");
    await unmount();
  });

  it("drops the chat link once the connection has a session and shows what it heard", async () => {
    setLocale(Locale.ZH_CN);
    const { container, unmount } = await render(presence({
      awaiting_first_message: false,
      last_received_at: 1_700_000_000,
      last_drop_reason: "unsupported_message_type",
      last_dropped_at: 1_700_000_100,
    }));

    expect(container.querySelector("a")).toBeNull();
    expect(container.querySelector(".plugin-im-presence-open")).toBeNull();
    expect(container.querySelector(".plugin-im-presence-activity code")?.textContent).toBe("unsupported_message_type");
    expect(container.querySelectorAll(".plugin-im-presence-activity dd").length).toBe(2);
    await unmount();
  });

  it("says why a refused connection hears nothing", async () => {
    const reason = "A stored permission rule forbids this secret binding.";
    const { container, unmount } = await render(presence({ awaiting_first_message: false, bot_name: "", app_id: "", refusal: reason }));

    expect(container.textContent).toContain(reason);
    expect(container.textContent).toContain("work");
    expect(container.querySelector(".plugin-im-presence-activity")).toBeNull();
    await unmount();
  });
});
