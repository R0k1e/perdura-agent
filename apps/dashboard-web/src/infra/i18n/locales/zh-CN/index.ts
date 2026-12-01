import type { Catalog, CatalogShape } from "@/infra/i18n/catalog";
import { zhCNApp } from "./app";
import { zhCNChannels } from "./channels";
import { zhCNChat } from "./chat";
import { zhCNEvents } from "./events";
import { zhCNFailure } from "./failure";
import { zhCNModelRegistry } from "./modelRegistry";
import { zhCNObservability } from "./observability";
import { zhCNPlugins } from "./plugins";
import { zhCNPrimitives } from "./primitives";
import { zhCNSettings } from "./settings";
import { zhCNSetup } from "./setup";
import { zhCNShell } from "./shell";
import { zhCNWorkbench } from "./workbench";
import { zhCNFiles } from "./files";
import { zhCNGlance } from "./glance";
import { zhCNTerms } from "./terms";
import { zhCNTimeline } from "./timeline";
import { zhCNPersonal } from "./personal";

export const zhCN = {
  app: zhCNApp,
  channels: zhCNChannels,
  chat: zhCNChat,
  events: zhCNEvents,
  failure: zhCNFailure,
  modelRegistry: zhCNModelRegistry,
  observability: zhCNObservability,
  plugins: zhCNPlugins,
  primitives: zhCNPrimitives,
  settings: zhCNSettings,
  setup: zhCNSetup,
  shell: zhCNShell,
  workbench: zhCNWorkbench,
  files: zhCNFiles,
  glance: zhCNGlance,
  terms: zhCNTerms,
  timeline: zhCNTimeline,
  personal: zhCNPersonal,
} as const satisfies CatalogShape<Catalog>;
