// @vitest-environment jsdom

import { afterEach, describe, expect, it } from "vitest";
import { en } from "@/infra/i18n/catalog";
import { zhCN } from "@/infra/i18n/locales/zh-CN";
import { Locale, resolveLocale, setLocale } from "@/infra/i18n/locale";
import { translate } from "@/infra/i18n/t";
import type { TranslationKey } from "@/infra/i18n/t";

function flattenCatalog(node: object, prefix = ""): Readonly<Record<string, string>> {
  const entries: Array<readonly [string, string]> = [];
  for (const [name, value] of Object.entries(node)) {
    const key = prefix.length === 0 ? name : `${prefix}.${name}`;
    if (typeof value === "string") {
      entries.push([key, value]);
      continue;
    }
    entries.push(...Object.entries(flattenCatalog(value, key)));
  }
  return Object.fromEntries(entries);
}

function placeholders(template: string): readonly string[] {
  return [...template.matchAll(/\{(\w+)\}/g)].map((match) => match[1]).sort();
}

afterEach(() => setLocale(Locale.EN));

describe("Dashboard locale authority", () => {
  it("resolves explicit preference before browser language", () => {
    expect(resolveLocale(Locale.EN, ["zh-CN"])).toBe(Locale.EN);
    expect(resolveLocale(Locale.ZH_CN, ["en-US"])).toBe(Locale.ZH_CN);
    expect(resolveLocale(null, ["zh-Hans-CN", "en-US"])).toBe(Locale.ZH_CN);
    expect(resolveLocale("zh", ["en-US"])).toBe(Locale.EN);
  });

  it("keeps exact key and placeholder parity", () => {
    const english = flattenCatalog(en);
    const chinese = flattenCatalog(zhCN);
    expect(Object.keys(chinese).sort()).toEqual(Object.keys(english).sort());
    for (const [key, template] of Object.entries(english)) {
      expect(placeholders(chinese[key]), key).toEqual(
        placeholders(template),
      );
    }
  });

  // A plural leaf is a plain object with `one`/`other` string properties, and
  // flattenCatalog recurses into any non-string value -- so a plural entry
  // decomposes into two flattened keys, `<key>.one` and `<key>.other`, each
  // compared on its own by the loop above. This is what makes the parity
  // test above compare a plural entry's categories individually -- English
  // `one` against Chinese `one`, `other` against `other` -- rather than
  // skipping the entry or comparing it as one opaque blob. Named explicitly
  // here, against a real converted entry, so a future change that makes
  // flattenCatalog (or the catalog leaf shape) stop decomposing plural
  // leaves fails loudly instead of silently narrowing what parity checks.
  it("compares a plural entry's placeholders per category, not as one blob", () => {
    const english = flattenCatalog(en);
    const chinese = flattenCatalog(zhCN);
    const pluralKey = "personal.resultCount";
    for (const category of ["one", "other"] as const) {
      const flatKey = `${pluralKey}.${category}`;
      expect(english[flatKey], flatKey).toBeTypeOf("string");
      expect(chinese[flatKey], flatKey).toBeTypeOf("string");
      expect(placeholders(chinese[flatKey]), flatKey).toEqual(placeholders(english[flatKey]));
    }
  });

  it("translates copy and formats parameters with the selected locale", () => {
    expect(translate(Locale.EN, "personal.activeWorkCount", { count: 1234 })).toBe(
      "1,234 active work items",
    );
    expect(translate(Locale.ZH_CN, "personal.activeWorkCount", { count: 1234 })).toBe(
      "1,234 项进行中",
    );
  });

  // One concept, one Chinese word, wherever the concept is named. English
  // writes "provider" for the model inference vendor in four domains and the
  // catalog answered with two different words for it; three plugin surfaces
  // were left in English while the same words were translated everywhere else.
  // A reader cannot tell a second word from a second thing, so the retired
  // spellings are named here and may not come back under any key.
  it("names each product concept by one Chinese word", () => {
    const chinese = flattenCatalog(zhCN);
    const converged = [
      // The model inference vendor: a plugin surface, a registry field, a
      // connect form (it reuses the registry label), and an account-usage row all name the same party.
      ["plugins.surface.provider.name", "模型服务商"],
      ["modelRegistry.editor.providerLabel", "模型服务商"],
      ["settings.modelsSection.accountUsage.unknownProvider", "未知模型服务商"],
      // A plugin surface names what a package contributes; the ui surface is a
      // rendered interface, and the type group that holds it uses the same word.
      ["plugins.filters.typeInterface", "界面"],
      ["plugins.surface.tool.name", "工具"],
      ["plugins.surface.skill.name", "技能"],
      ["plugins.surface.ui.name", "界面"],
      // Stored credential material: a Settings surface, its groups, a plugin
      // detail row and a chat card all name the same thing. Settings kept the
      // English word while chat had already translated it.
      ["settings.builtIn.surfaces.secrets", "密钥"],
      ["settings.builtIn.groups.storedSecrets", "已存储的密钥"],
      ["settings.secretsSection.addSecret", "添加密钥"],
      ["plugins.detail.mcpSecretReference", "密钥引用"],
      ["plugins.detail.credentialModeApiKey", "API 密钥"],
      ["chat.interactionCards.secretRequestBadge", "密钥请求"],
      // Technical evidence retains Step; ordinary progress uses business copy.
      ["workbench.stepDetailInspector.stepLabel", "Step"],
      ["workbench.stepDetailInspector.stepIdentityLabel", "技术标识"],
      ["chat.channelThread.jumpToOriginatingStep", "跳至发送 Step"],
      ["observability.runtime.stepsLabel", "Step"],
      ["personal.executionSteps", "步骤"],
    ] as const satisfies ReadonlyArray<readonly [TranslationKey, string]>;

    for (const [key, expected] of converged) {
      expect(translate(Locale.ZH_CN, key), key).toBe(expected);
    }

    // What a builtin value resolves to when no scope set it. One template
    // answers for every scoped field and every control kind, so a reader meets
    // this marker once per surface rather than once per field.
    expect(
      translate(Locale.ZH_CN, "primitives.scopedValue.default", { value: "20" }),
    ).toBe("20（默认）");

    const chineseCopy = Object.values(chinese).join("\n");
    const retired: ReadonlyArray<readonly [string, RegExp]> = [
      ["provider as 提供方", /提供方/u],
      ["provider as 提供商", /提供商/u],
      ["untranslated Tool", /\bTools?\b/u],
      ["untranslated Skill", /\bSkills?\b/u],
      ["untranslated UI", /\bUI\b/u],
      ["untranslated Secret", /\bSecrets?\b/u],
      ["untranslated API Key", /\bAPI Key\b/u],
      ["untranslated inherit", /\(inherit\)/u],
    ];

    for (const [concept, spelling] of retired) {
      expect(chineseCopy, concept).not.toMatch(spelling);
    }
  });

  it("rejects known context-free machine-translation vocabulary", () => {
    const chineseCopy = Object.values(flattenCatalog(zhCN)).join("\n");
    const rejected = [
      "最后的火",
      "下一场火灾",
      "火灾历史",
      "工作机会",
      "改装{value}",
      "先进的",
      "论点",
      "代币",
    ];

    for (const phrase of rejected) {
      expect(chineseCopy, phrase).not.toContain(phrase);
    }
  });

  it("retains strict parameter validation in every locale", () => {
    expect(() => translate(Locale.ZH_CN, "personal.activeWorkCount")).toThrow(
      'missing param "count"',
    );
    expect(() =>
      translate(Locale.ZH_CN, "personal.activeWorkCount", { count: 1, extra: 2 }),
    ).toThrow("unused param(s) [extra]");
  });
});
