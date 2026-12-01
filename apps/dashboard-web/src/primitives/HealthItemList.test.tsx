// @vitest-environment node
import { renderToStaticMarkup } from "react-dom/server";
import { afterEach, expect, it } from "vitest";
import { HealthItemList } from "./HealthItemList";
import { Locale, setLocale } from "@/infra/i18n/locale";
import { t } from "@/infra/i18n/t";

afterEach(() => setLocale(Locale.EN));
it("projects recorded system diagnostic labels while preserving diagnostic evidence", () => {
  setLocale(Locale.ZH_CN);
  const html = renderToStaticMarkup(<HealthItemList items={[{ id: "instance", title: "Instance directory", status: "ok", message: "Recorded path /srv/instance", code: null }]} />);
  expect(html.match(/<strong>(.*?)<\/strong>/)?.[1]).toBe(t("settings.builtIn.fields.instanceDirectory.title"));
  expect(html).toContain("Recorded path /srv/instance");
});

it.each([
  ["instance.dir", "Instance directory", "Instance directory is available at /srv/instance.", "observability.checkMessages.instanceAvailable", { value: "/srv/instance" }],
  ["runtime.phase", "Runtime lifecycle", "Resident runtime state is available.", "observability.checkMessages.runtimeAvailable", {}],
  ["model.config", "Model configuration", "Model primary is configured and ready for connectivity test.", "observability.checkMessages.modelReady", { value: "primary" }],
] as const)("localizes the generated %s description and preserves raw error evidence", (id, title, message, key, params) => {
  setLocale(Locale.ZH_CN);
  const evidence = "ProviderError: upstream rejected model primary at /srv/instance";
  const html = renderToStaticMarkup(<HealthItemList items={[
    { id, title, status: "ok", message, code: null },
    { id: "provider-error", title, status: "failed", message: evidence, code: "upstream_failure" },
  ]} />);
  const descriptions = [...html.matchAll(/<span>(.*?)<\/span>/g)].map((match) => match[1]);
  expect(descriptions).toEqual([t(key, params), evidence]);
});
