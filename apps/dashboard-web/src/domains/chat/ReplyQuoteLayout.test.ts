// @vitest-environment node

import { Grid, Row } from "@/primitives/StyleUtilities";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";
import { useStyledPage } from "@/styles/testUtils";
import { Locale, setLocale } from "@/infra/i18n/locale";
import { ReplyQuote } from "./ReplyQuote";

const quote = (preview: string, senderDisplayName: string) => ({ messageId: "m", preview, senderDisplayName });
const LONG = {
  [Locale.EN]: "Give me an application page for the briefing, or connect it with the task list and the notes so that everything for today sits together in one place. ".repeat(3),
  [Locale.ZH_CN]: "简报给我一个应用页面，或者说和滴答清单以及 mindatlas 联动，把今天的任务和笔记放在一起，这样我打开就能看到全部内容。".repeat(3),
};

function markup(locale: keyof typeof LONG) {
  const value = quote(LONG[locale], "Assistant");
  return `<div style="width:100%;padding:16px;background:var(--paper)">${renderToStaticMarkup(createElement(ReplyQuote, { className: "chat-reply-quote--composer", label: "Replying to Assistant", onDismiss: () => undefined, quote: value }))}</div>
  ${renderToStaticMarkup(createElement(Row, { gap: "tight", className: "chat-bubble-row chat-bubble-row--agent", style: {"padding":"16px"}, dangerouslySetInnerHTML: { __html: `${renderToStaticMarkup(createElement(Grid, { columns: "implicit", gap: "tight", className: "chat-bubble", id: "agent", dangerouslySetInnerHTML: { __html: `${renderToStaticMarkup(createElement(ReplyQuote, { quote: value, onOpenReplyThread: () => undefined }))}<p>Reply</p>` } }))}` } }))}
  ${renderToStaticMarkup(createElement(Row, { gap: "tight", className: "chat-bubble-row chat-bubble-row--user", style: {"padding":"16px"}, dangerouslySetInnerHTML: { __html: `${renderToStaticMarkup(createElement(Grid, { columns: "implicit", gap: "tight", className: "chat-bubble", id: "user", dangerouslySetInnerHTML: { __html: `${renderToStaticMarkup(createElement(ReplyQuote, { quote: value }))}<p>Reply</p>` } }))}` } }))}`;
}

describe("reply quote card", () => {
  const renderStyledPage = useStyledPage();

  it.each([[1280, Locale.EN], [390, Locale.EN], [1280, Locale.ZH_CN], [390, Locale.ZH_CN]] as const)("is an unfilled hairline card clamped to two lines at %i (%s)", async (width, locale) => {
    setLocale(locale);
    const page = await renderStyledPage({ markup: markup(locale), viewport: { width, height: 700 } });
    if (process.env.QUOTE_SHOT !== undefined) await page.screenshot({ path: `${process.env.QUOTE_SHOT}/quote-${width}-${locale}.png` });
    const measured = await page.evaluate(() => [...document.querySelectorAll<HTMLElement>(".chat-reply-quote")].map((card) => {
      const style = getComputedStyle(card);
      const preview = card.querySelector<HTMLElement>(".chat-reply-quote-preview")!;
      const sender = card.querySelector<HTMLElement>(".chat-reply-quote-sender")!;
      return {
        fill: style.backgroundColor,
        hairline: style.boxShadow,
        radius: Number.parseFloat(style.borderTopLeftRadius),
        marker: getComputedStyle(card, "::before").content,
        previewRows: Math.round(preview.getBoundingClientRect().height / Number.parseFloat(getComputedStyle(preview).lineHeight)),
        senderOneLine: sender.getBoundingClientRect().height < 2 * Number.parseFloat(getComputedStyle(sender).fontSize),
        contained: card.getBoundingClientRect().right <= innerWidth,
      };
    }));
    expect(measured).toHaveLength(3);
    for (const card of measured) {
      expect(card.fill).toBe("rgba(0, 0, 0, 0)");
      expect(card.hairline).toContain("inset");
      expect(card.radius).toBeGreaterThan(0);
      expect(card.marker).toBe("none");
      expect(card.previewRows).toBe(2);
      expect(card.senderOneLine).toBe(true);
      expect(card.contained).toBe(true);
    }
    const dismiss = await page.locator(".chat-reply-quote-dismiss").boundingBox();
    expect(dismiss?.width).toBeGreaterThan(0);
  });
});
