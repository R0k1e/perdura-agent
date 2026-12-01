// Single authority for the UI copy catalog. Each domain module contributes a leaf
// namespace; this file assembles them into the one catalog tree every `t()` call
// resolves keys against. `zh` is the declared first target locale (translation
// deferred) — keep the tree shape locale-agnostic so a future `zh.ts` can mirror it.
import { app } from "@/infra/i18n/domains/app";
import { channels } from "@/infra/i18n/domains/channels";
import { chat } from "@/infra/i18n/domains/chat";
import { modelRegistry } from "@/infra/i18n/domains/modelRegistry";
import { observability } from "@/infra/i18n/domains/observability";
import { plugins } from "@/infra/i18n/domains/plugins";
import { primitives } from "@/infra/i18n/domains/primitives";
import { events } from "@/infra/i18n/domains/events";
import { failure } from "@/infra/i18n/domains/failure";
import { settings } from "@/infra/i18n/domains/settings";
import { setup } from "@/infra/i18n/domains/setup";
import { shell } from "@/infra/i18n/domains/shell";
import { workbench } from "@/infra/i18n/domains/workbench";
import { files } from "@/infra/i18n/domains/files";
import { glance } from "@/infra/i18n/domains/glance";
import { terms } from "@/infra/i18n/domains/terms";
import { timeline } from "@/infra/i18n/domains/timeline";
import { personal } from "@/infra/i18n/domains/personal";

export const en = {
  app,
  channels,
  chat,
  modelRegistry,
  observability,
  plugins,
  primitives,
  events,
  failure,
  settings,
  setup,
  shell,
  workbench,
  files,
  glance,
  terms,
  timeline,
  personal,
} as const;

export type Catalog = typeof en;

// A plural catalog leaf: one full sentence per CLDR cardinal category this
// app supports (only the categories English and Chinese actually use). Both
// categories are required, never optional -- a locale that does not inflect
// still states its wording for both, explicitly, rather than leaving one
// category to silently fall back to the other's text. `t.ts` selects between
// them with `Intl.PluralRules`; a call site never chooses a category itself.
export type PluralForms = {
  readonly one: string;
  readonly other: string;
};

export type CatalogShape<T> = {
  readonly [K in keyof T]: T[K] extends string
    ? string
    : T[K] extends PluralForms
      ? PluralForms
      : CatalogShape<T[K]>;
};
