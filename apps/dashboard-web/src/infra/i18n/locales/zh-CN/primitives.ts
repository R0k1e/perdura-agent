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
