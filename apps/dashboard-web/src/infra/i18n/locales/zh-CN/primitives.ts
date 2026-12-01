import type { CatalogShape } from "@/infra/i18n/catalog";
import { primitives } from "@/infra/i18n/domains/primitives";

export const zhCNPrimitives = {
  healthOutput: { fullOutput: "完整输出" },
  healthStatus: { ok: "正常", warning: "警告", failed: "失败", unknown: "未知" },
  "allItems": "全部 {count} 项",
  "moreItems": "再显示 {count} 项",
  "moreItemsWithoutCount": "显示更多",


  "openList": "查看完整列表",
  "loadMoreItems": "加载更多项目",
  "appDialog": {
    "currentView": "预览布局：{view}",
    "moreActions": "更多操作",
    "closeSidePreview": "关闭预览，回到对话",
    "closeButton": "关闭对话框",
    "viewGroup": "预览布局",
    "viewSide": "侧边栏",
    "viewCentred": "居中",
    "viewFull": "全屏"
  },
  "span": { "days": "{count} 天", "hours": "{count} 小时", "minutes": "{count} 分", "seconds": "{count} 秒", "underSecond": "不到 1 秒" },
  "byteSize": {
    "bytes": "{value} B",
    "kilobytes": "{value} KB",
    "megabytes": "{value} MB",
    "gigabytes": "{value} GB"
  },
  "confirmDialog": {
    "cancelButton": "取消",
    "workingButton": "处理中…"
  },
  "codeBlock": {
    wrapToggle: "自动换行（Alt+Z）", "copyButton": "复制代码"
  },
  "markdownBlock": {
    "viewSourceButton": "原文",
    "viewRenderedButton": "渲染"
  },
  "clampedBlock": {
    "showAll": "展开全部",
    "showLess": "收起"
  },
  "recordedValue": {
    "nullLabel": "null",
  },
  "promptComposition": {
    "charactersTemplate": "{count} 字符",
    "grewTemplate": "+{count}",
    "shrankTemplate": "−{count}",
    "segmentTooltipTemplate": "{label} — {count} 字符，占 prompt 的 {percent}%",
    "segmentDrillTooltipTemplate": "{label} — {count} 字符，占 prompt 的 {percent}% · 展开它的分节",
    "drillHeadingTemplate": "{label}，按分节",
    "turnTooltipTemplate": "第 {step} 步 — 读入 {read}，写出 {wrote}",
    "turnUnansweredTooltipTemplate": "第 {step} 步 — 读入 {read}，未记录生成结果",
    "currentMailboxTooltipTemplate": "本 Step 的信箱 — {count} 字符",
    "separatorTooltipTemplate": "各部分之间的连接 — {count} 字符",
    "boundaryRoutingLabel": "路由前缀",
    "boundaryRoutingTooltipTemplate": "路由前缀 — 本次请求据以选择缓存条目的 {count} 字符，不代表实际命中到此处",
    "boundaryExtendedLabel": "缓存范围",
    "boundaryExtendedTooltipTemplate": "缓存范围 — 经由 Code History 延伸、请求缓存的 {count} 字符，不代表实际命中到此处",
    "boundaryRetainedTailLabel": "保留尾部",
    "boundaryRetainedTailTooltipTemplate": "保留尾部 — 延伸至最后一个保留轮次末尾、请求缓存的 {count} 字符，不代表实际命中到此处"
  },
  "settingsDisplay": {
    "copyValueButton": "复制 {label}"
  },
  "scopedValue": {
    "default": "{value}（默认）",
    "inherited": "{value}（继承）",
    "unset": "未设置"
  },
  "timezonePicker": {
    "noMatches": "没有匹配的时区",
    "searchLabel": "搜索时区"
  },
  "timeFormat": {
    "unrecorded": "未记录"
  }
} as const satisfies CatalogShape<typeof primitives>;
