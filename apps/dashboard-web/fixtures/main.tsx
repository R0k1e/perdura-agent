import { createRoot } from "react-dom/client";
import { QueryClientProvider } from "@tanstack/react-query";
import { AppProviders } from "@/app/providers";
import { AppShell } from "@/shell/AppShell";
import { useCodeRuns } from "@/domains/workbench/codeRunQueries";
import { Locale, localeFromTag, setLocale } from "@/infra/i18n/locale";
import { getRuntimeServices } from "./runtimeServices";
import { fixtureApi } from "./transport";
import "@fontsource-variable/inter";
import "@fontsource-variable/geist-mono";
import "@fontsource/young-serif/latin-400.css";
import "@/styles/index.css";
import "./catalog.css";
// `?locale=en` reads the fixture in English; it opens in Chinese otherwise.
const params = new URLSearchParams(location.search);
document.documentElement.dataset.fixtureTheme = params.get("theme") === "dark" ? "dark" : "light";
setLocale(localeFromTag(params.get("locale")) ?? Locale.ZH_CN);
const root = document.getElementById("root");
if (root === null) throw new Error("Fixture root is missing");
const app = <AppProviders><AppShell /></AppProviders>;
function FailedCodeRunReady() {
  // Render the failed workspace with its Inference's CodeRuns already available to See details.
  const codeRuns = useCodeRuns(fixtureApi, { connectionId: "local", contextId: "reports", inferenceId: "reports-run" });
  if (codeRuns.isError) throw codeRuns.error;
  return codeRuns.isSuccess ? app : null;
}
createRoot(root).render(params.get("fixture") === "failed-code-run-ready"
  ? <QueryClientProvider client={getRuntimeServices().queryClient}><FailedCodeRunReady /></QueryClientProvider>
  : app);
