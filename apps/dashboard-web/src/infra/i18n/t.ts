import { en } from "@/infra/i18n/catalog";
import type { Catalog, CatalogShape, PluralForms } from "@/infra/i18n/catalog";
import { Locale, getLocale } from "@/infra/i18n/locale";
import { zhCN } from "@/infra/i18n/locales/zh-CN";

// The accumulated dot path, once a leaf terminates it (a string leaf or a
// plural leaf). Shared by both terminal branches of `DotPaths` below so a
// plural leaf's key is computed on exactly the same terms as a string leaf's.
type TerminalDotPath<Prefix extends string> = Prefix extends `${infer Head}.` ? Head : never;

// Dot-joined union of every leaf path in the catalog tree, e.g. "shell.sidebar.collapse".
// This is the sole legal shape of a translation key — computed from the catalog itself
// so adding a catalog entry automatically extends the accepted key set (single authority:
// the catalog is the schema, `TranslationKey` is a projection, never hand-maintained).
// A plural leaf (`PluralForms`, one object per locale carrying every declared category)
// terminates the path exactly like a string leaf: it is one translation key, never one
// key per category — a call site chooses a count, never a category.
type DotPaths<T, Prefix extends string = ""> = T extends string
  ? TerminalDotPath<Prefix>
  : T extends PluralForms
    ? TerminalDotPath<Prefix>
    : {
        [K in keyof T & string]: DotPaths<T[K], `${Prefix}${K}.`>;
      }[keyof T & string];

export type TranslationKey = DotPaths<Catalog>;

export type TranslationParams = Readonly<Record<string, number | string>>;

// Runtime mirror of the `PluralForms` type: recognises a plural leaf by
// shape, the same way `DotPaths`/`CatalogShape` recognise it structurally
// at the type level, since a plain JS object carries no type information
// once the catalog module has evaluated.
function isPluralForms(value: unknown): value is PluralForms {
  return (
    typeof value === "object" &&
    value !== null &&
    typeof (value as Record<string, unknown>).one === "string" &&
    typeof (value as Record<string, unknown>).other === "string"
  );
}

function resolveCatalogLeaf(catalog: CatalogShape<Catalog>, key: TranslationKey): string | PluralForms {
  const segments = key.split(".");
  let node: unknown = catalog;
  for (const segment of segments) {
    if (typeof node !== "object" || node === null || !(segment in node)) {
      throw new Error(
        `t(): unknown translation key segment "${segment}" in "${key}" (infra/i18n/t.ts resolveLeaf)`,
      );
    }
    node = (node as Record<string, unknown>)[segment];
  }
  if (typeof node === "string" || isPluralForms(node)) {
    return node;
  }
  throw new Error(
    `t(): key "${key}" does not resolve to a string or plural leaf (infra/i18n/t.ts resolveLeaf) — got ${typeof node}`,
  );
}

function resolveLeaf(locale: Locale, key: TranslationKey): string | PluralForms {
  if (locale === Locale.EN) {
    return resolveCatalogLeaf(en, key);
  }
  return resolveCatalogLeaf(zhCN, key);
}

const PLURAL_CATEGORIES = ["one", "other"] as const;
type PluralCategory = (typeof PLURAL_CATEGORIES)[number];

function isPluralCategory(category: string): category is PluralCategory {
  return (PLURAL_CATEGORIES as readonly string[]).includes(category);
}

// Selects the declared form for a plural leaf. The category comes from
// `Intl.PluralRules`, the same standard resolver `Intl.NumberFormat` already
// provides for numbers below — never a hand-written "is it one" rule. A call
// site passes only `count`; it never computes or passes a category itself.
function resolvePluralTemplate(
  locale: Locale,
  key: TranslationKey,
  forms: PluralForms,
  params: TranslationParams | undefined,
): string {
  const count = params?.count;
  if (typeof count !== "number") {
    throw new Error(
      `t(): plural key "${key}" requires a numeric "count" param to select a category (infra/i18n/t.ts) — got ${typeof count}`,
    );
  }
  const category = new Intl.PluralRules(locale).select(count);
  if (!isPluralCategory(category)) {
    throw new Error(
      `t(): plural key "${key}" has no declared "${category}" category for locale "${locale}" at count ${count} (infra/i18n/t.ts)`,
    );
  }
  return forms[category];
}

// No `Date` case, deliberately: rendering an instant resolves it in the zone
// the reader chose, and `primitives/timeFormat` is the only place that knows
// which zone that is. A second path here would silently ignore the setting.
function formatParam(locale: Locale, value: number | string): string {
  if (typeof value === "number") {
    return new Intl.NumberFormat(locale).format(value);
  }
  return value;
}

const PLACEHOLDER_PATTERN = /\{(\w+)\}/g;

/**
 * Single authority for resolving UI copy. `key` is a dot path into the catalog
 * (`infra/i18n/catalog.ts`); `params` fill ICU-style `{name}` placeholders in the
 * resolved string — numbers and dates are localized via `Intl.*`, never string-built
 * by the call site. When the leaf is a plural entry, the form is chosen by
 * `Intl.PluralRules(locale).select(params.count)`, never by the call site — a
 * call site passes a `count` and nothing else about number. Missing/extra
 * params and unresolved placeholders throw: a mistranslated call site fails
 * loudly instead of shipping `{name}` to the UI.
 */
export function t(key: TranslationKey, params?: TranslationParams): string {
  return translate(getLocale(), key, params);
}

export function translate(
  locale: Locale,
  key: TranslationKey,
  params?: TranslationParams,
): string {
  const leaf = resolveLeaf(locale, key);
  const template = typeof leaf === "string" ? leaf : resolvePluralTemplate(locale, key, leaf, params);
  const usedParamNames = new Set<string>();
  const resolved = template.replace(PLACEHOLDER_PATTERN, (placeholder, name: string) => {
    if (params === undefined || !(name in params)) {
      throw new Error(
        `t(): missing param "${name}" for placeholder "${placeholder}" in key "${key}" (infra/i18n/t.ts) — template is "${template}"`,
      );
    }
    usedParamNames.add(name);
    return formatParam(locale, params[name] as number | string);
  });
  const unusedParamNames = params === undefined ? [] : Object.keys(params).filter((name) => !usedParamNames.has(name));
  if (unusedParamNames.length > 0) {
    throw new Error(
      `t(): unused param(s) [${unusedParamNames.join(", ")}] passed for key "${key}" (infra/i18n/t.ts) — template is "${template}"`,
    );
  }
  return resolved;
}
