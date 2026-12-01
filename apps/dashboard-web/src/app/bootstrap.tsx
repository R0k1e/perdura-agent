import { lazy, StrictMode, Suspense, useSyncExternalStore } from "react";
import { createRoot, type Root } from "react-dom/client";
import { RouterProvider } from "@tanstack/react-router";
import { SingleApplication } from "./SingleApplication";
import { AppProviders } from "./providers";
import { router } from "./router";
import "@fontsource-variable/inter";
import "@fontsource-variable/geist-mono";
import "@fontsource/young-serif/latin-400.css";
import "@/styles/index.css";
import { getLocale, subscribeLocale } from "@/infra/i18n/locale";

const RouterDevtools =
  import.meta.env.DEV
    ? lazy(() =>
        import("@tanstack/react-router-devtools").then((module) => ({
          default: module.TanStackRouterDevtools,
        })),
      )
    : null;

const rootElement = document.getElementById("root");

if (rootElement === null) {
  throw new Error("Dashboard root element was not found.");
}

function DashboardApplication() {
  useSyncExternalStore(subscribeLocale, getLocale, getLocale);
  return (
    <AppProviders>
      <RouterProvider router={router} />
      {RouterDevtools !== null ? (
        <Suspense fallback={null}>
          <RouterDevtools position="bottom-right" router={router} />
        </Suspense>
      ) : null}
    </AppProviders>
  );
}

// One React root per container, even if this module is evaluated more than
// once. It is evaluated once in a built bundle, but the dev server can re-run
// it on a hot update, and `createRoot` on a container that already has a root
// does not replace the first one — it mounts a second, complete copy of the
// application over the top of it. Both copies then render, subscribe and
// fetch, and because they overlap exactly, the page looks correct while every
// count taken from the DOM is doubled and the top copy silently swallows
// clicks meant for the one beneath. That has already been mistaken for a
// product defect three times in this repository's history; the guard is
// cheaper than diagnosing it a fourth.
// The root is remembered on the container element, not in a module-scope
// variable: a module-scope one is re-created by the very re-evaluation this
// guards against, so it would never see the first root. The element outlives
// every evaluation of this module, which is exactly the lifetime the guard
// needs.
type DashboardRootHost = HTMLElement & { __perduraDashboardRoot?: Root };
const host = rootElement as DashboardRootHost;
const root = host.__perduraDashboardRoot ?? createRoot(host);
host.__perduraDashboardRoot = root;

root.render(
  <StrictMode>
    {window.location.origin === "http://plugin-ui.perdura.invalid" ? <SingleApplication /> : <DashboardApplication />}
  </StrictMode>,
);
