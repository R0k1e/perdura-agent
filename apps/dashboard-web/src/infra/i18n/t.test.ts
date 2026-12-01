// @vitest-environment jsdom

import { describe, expect, it } from "vitest";
import { en } from "@/infra/i18n/catalog";
import { zhCN } from "@/infra/i18n/locales/zh-CN";
import { Locale } from "@/infra/i18n/locale";
import { translate } from "@/infra/i18n/t";
import type { TranslationKey } from "@/infra/i18n/t";

const PLACEHOLDER_PATTERN = /\{(\w+)\}/g;

type PluralForms = { readonly one: string; readonly other: string };

function isPluralFormsValue(value: unknown): value is PluralForms {
  return (
    typeof value === "object" &&
    value !== null &&
    typeof (value as Record<string, unknown>).one === "string" &&
    typeof (value as Record<string, unknown>).other === "string"
  );
}

// Discovers every plural leaf in the English catalog structurally, by shape,
// not by name -- so this list grows with the catalog instead of drifting out
// of sync with it, and a future plural entry is covered for free.
function discoverPluralLeaves(
  node: object,
  prefix = "",
): ReadonlyArray<readonly [TranslationKey, PluralForms]> {
  const found: Array<readonly [string, PluralForms]> = [];
  for (const [name, value] of Object.entries(node)) {
    const key = prefix.length === 0 ? name : `${prefix}.${name}`;
    if (typeof value === "string") {
      continue;
    }
    if (isPluralFormsValue(value)) {
      found.push([key, value]);
      continue;
    }
    found.push(...discoverPluralLeaves(value as object, key));
  }
  return found as ReadonlyArray<readonly [TranslationKey, PluralForms]>;
}

const pluralLeaves = discoverPluralLeaves(en);

describe("plural catalog leaves", () => {
  it("finds the catalog's plural entries", () => {
    // Guards the discovery walk above: if this ever drops to zero, every
    // other test in this block would pass vacuously.
    //
    // Five when the plural mechanism was written; three now. The queued-send
    // surface was rebuilt without an attachment count, taking
    // `chat.channelChatSurface.attachmentCount` and
    // `messageWithAttachmentCount` with it, so two of the five entries the
    // conversion produced no longer name any copy this product states. The
    // bound tracks how many plural entries exist, not how many once did.
    expect(pluralLeaves.length).toBeGreaterThanOrEqual(3);
  });

  // The original defect: an English plural morpheme glued directly onto
  // Chinese wording. Stated against every plural entry the catalog declares,
  // not a fixed list of five keys, so a future plural entry is covered by
  // construction rather than by remembering to extend a list.
  it("never glues a Latin letter onto rendered Chinese wording, for every declared plural entry", () => {
    const gluedLatinLetter = /\p{Script=Han}[A-Za-z]/u;
    for (const [key, englishForms] of pluralLeaves) {
      const extraParams: Record<string, number | string> = {};
      for (const match of englishForms.other.matchAll(PLACEHOLDER_PATTERN)) {
        if (match[1] !== "count") {
          extraParams[match[1]] = "x";
        }
      }
      for (const count of [1, 2, 9]) {
        const rendered = translate(Locale.ZH_CN, key, { ...extraParams, count });
        expect(rendered, `${key} at count=${count}`).not.toMatch(gluedLatinLetter);
      }
    }
  });

  it("selects English one for a single item and other for many", () => {
    expect(translate(Locale.EN, "personal.resultCount", { count: 1 })).toBe(
      "1 result",
    );
    expect(translate(Locale.EN, "personal.resultCount", { count: 9 })).toBe(
      "9 results",
    );
  });

  it("renders the same Chinese sentence for one and for many, because Chinese does not inflect", () => {
    expect(translate(Locale.ZH_CN, "personal.resultCount", { count: 1 })).toBe(
      "1 项成果",
    );
    expect(translate(Locale.ZH_CN, "personal.resultCount", { count: 9 })).toBe(
      "9 项成果",
    );
  });

  it("throws naming the key when a plural entry resolves with no numeric count", () => {
    expect(() => translate(Locale.EN, "personal.resultCount")).toThrow(
      /personal\.resultCount/,
    );
    expect(() =>
      translate(Locale.EN, "personal.resultCount", {
        count: "nine" as unknown as number,
      }),
    ).toThrow(/personal\.resultCount/);
  });

  it("leaves a non-plural entry's resolution unaffected", () => {
    expect(translate(Locale.EN, "personal.activeWorkCount", { count: 1234 })).toBe(
      "1,234 active work items",
    );
    expect(translate(Locale.ZH_CN, "personal.activeWorkCount", { count: 1234 })).toBe(
      "1,234 项进行中",
    );
  });

  it("declares every discovered plural entry with both categories, in both locales", () => {
    // Mirrors CatalogShape's own compile-time guarantee at runtime: a plural
    // leaf is never partially declared.
    for (const [key] of pluralLeaves) {
      const segments = key.split(".");
      let zhNode: unknown = zhCN;
      for (const segment of segments) {
        zhNode = (zhNode as Record<string, unknown>)[segment];
      }
      expect(isPluralFormsValue(zhNode), key).toBe(true);
    }
  });
});
