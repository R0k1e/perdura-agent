import { lazy, type ComponentType, type LazyExoticComponent } from "react";
import type { WorkspaceCenterKind } from "./workspaceStore";

type CenterPage = Readonly<{ component: LazyExoticComponent<ComponentType>; preload: () => Promise<void> }>;

function centerPage(load: () => Promise<{ default: ComponentType }>): CenterPage {
  return { component: lazy(load), preload: async () => { await load(); } };
}

export const builtinCenterPages: Readonly<Record<Exclude<WorkspaceCenterKind, "setup">, CenterPage>> = {
  home: centerPage(() => import("@/domains/personal/PersonalRouteViews").then((module) => ({ default: module.HomeRouteView }))),
  work: centerPage(() => import("@/domains/personal/WorkRouteView").then((module) => ({ default: module.WorkRouteView }))),
  settings: centerPage(() => import("@/domains/settings/SettingsRouteView").then((module) => ({ default: module.BackendSettingsRouteView }))),
  receipts: centerPage(() => import("@/domains/personal/GlobalReceiptsRoute").then((module) => ({ default: module.GlobalReceiptsRoute }))),
  apps: centerPage(() => import("@/domains/personal/GlobalAppsRoute").then((module) => ({ default: module.GlobalAppsRoute }))),
  app: centerPage(() => import("@/domains/personal/AppPageRoute").then((module) => ({ default: module.AppPageRoute }))),
  history: centerPage(() => import("@/domains/personal/GlobalHistoryRoute").then((module) => ({ default: module.GlobalHistoryRoute }))),
};

export function resolveBuiltinCenterPage(center: WorkspaceCenterKind): CenterPage {
  return builtinCenterPages[center === "setup" ? "home" : center];
}
