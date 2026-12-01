import { createRouter } from "@tanstack/react-router";
import { rootRoute } from "@/routes/__root";
import { LoadingIndicator } from "@/primitives/LoadingIndicator";
import { t } from "@/infra/i18n/t";

const routeTree = rootRoute;

export const router = createRouter({
  routeTree,
  defaultPreload: "intent",
  defaultStructuralSharing: true,
  defaultPendingComponent: () => (
    <div className="route-pending">
      <LoadingIndicator label={t("app.router.pendingLabel")} />
    </div>
  ),
  defaultNotFoundComponent: () => <div className="route-pending">{t("app.router.notFound")}</div>,
});

declare module "@tanstack/react-router" {
  interface Register {
    router: typeof router;
  }
}
