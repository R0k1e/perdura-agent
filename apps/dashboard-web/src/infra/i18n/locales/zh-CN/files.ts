import type { CatalogShape } from "@/infra/i18n/catalog";
import { files } from "@/infra/i18n/domains/files";

export const zhCNFiles = {
  "tree": {
    "folderPath": "文件夹路径",
    "name": "名称",
    "size": "大小",
    "modified": "修改时间",
    "loading": "正在加载文件",
    "empty": "这个文件夹是空的",
    "emptyBody": "存到这里的文件会显示在这里。",
    "error": "无法列出文件。",
  },
  directoryBrowser: {
    "browserHome": "后端主目录",
    "browserPathLabel": "目录路径 —— 输入或粘贴后按回车打开",
    "browserPathSuggestions": "匹配的目录",
    "browserParent": "打开上级目录",
    "browserLoading": "正在加载后端目录",
    "browserEmpty": "当前目录没有子目录。",
    "browserNoSelection": "未选择目录",
    "browserSelection": "已选择：{value}"
  },
  "content": {
    "loading": "正在加载文件预览",
    "loadError": "加载文件失败。",
    "linkUnavailable": "此文件预览不包含链接指向的页面。你可以下载原始文件。",
    "reading": "阅读"
  }
} as const satisfies CatalogShape<typeof files>;
