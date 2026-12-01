// @vitest-environment jsdom

import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, describe, expect, it } from "vitest";
import { LocaleProvider, useLocale } from "@/infra/i18n/LocaleProvider";
import { Locale, LOCALE_STORAGE_KEY, setLocale } from "@/infra/i18n/locale";
import { t } from "@/infra/i18n/t";

globalThis.IS_REACT_ACT_ENVIRONMENT = true;

function LocaleProbe() {
  const { locale, setLocale: selectLocale } = useLocale();
  return (
    <div>
      <span data-testid="copy">{t("settings.language.rowLabel")}</span>
      <span data-testid="locale">{locale}</span>
      <input data-testid="state" defaultValue="preserved" />
      <button onClick={() => selectLocale(Locale.ZH_CN)}>中文</button>
    </div>
  );
}

afterEach(() => {
  setLocale(Locale.EN);
  window.localStorage.clear();
  document.documentElement.lang = "en";
  document.body.replaceChildren();
});

describe("LocaleProvider", () => {
  it("switches mounted copy without remounting application state", async () => {
    const container = document.createElement("div");
    document.body.append(container);
    const root = createRoot(container);
    await act(async () => {
      root.render(
        <LocaleProvider>
          <LocaleProbe />
        </LocaleProvider>,
      );
    });
    const input = container.querySelector<HTMLInputElement>('[data-testid="state"]');
    if (input === null) {
      throw new Error("LocaleProvider.test.tsx: state input did not render");
    }
    input.value = "edited";
    await act(async () => {
      container.querySelector<HTMLButtonElement>("button")?.click();
    });

    expect(container.querySelector('[data-testid="copy"]')?.textContent).toBe("显示语言");
    expect(container.querySelector('[data-testid="locale"]')?.textContent).toBe("zh-CN");
    expect(input.value).toBe("edited");
    expect(document.documentElement.lang).toBe("zh-CN");
    expect(window.localStorage.getItem(LOCALE_STORAGE_KEY)).toBe("zh-CN");
    await act(async () => root.unmount());
  });
});
