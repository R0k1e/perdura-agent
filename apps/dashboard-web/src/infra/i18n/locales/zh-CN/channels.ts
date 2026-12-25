import type { CatalogShape } from "@/infra/i18n/catalog";
import { channels } from "@/infra/i18n/domains/channels";

export const zhCNChannels = {
  "rail": {
    "empty": "还没有对话",
    "emptyBody": "和这个工作区里 Perdura 的消息会出现在这里。",
  },
} as const satisfies CatalogShape<typeof channels>;
