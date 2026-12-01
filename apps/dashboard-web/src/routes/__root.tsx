import { createRootRoute } from "@tanstack/react-router";
import { AppShell } from "@/shell/AppShell";

export const rootRoute = createRootRoute({
  component: AppShell,
});
