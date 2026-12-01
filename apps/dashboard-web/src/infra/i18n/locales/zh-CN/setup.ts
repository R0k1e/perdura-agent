import type { CatalogShape } from "@/infra/i18n/catalog";
import { setup } from "@/infra/i18n/domains/setup";

export const zhCNSetup = {
  executionEnvironment: {
    "recheckFailed": "重新检查失败，保留上次检查结果。",
    "terminal": "在运行当前连接的主机的源码目录终端运行",
    "ready": "已验证",
    "coreUnavailable": "核心运行时需要修复",
    "browserUnavailable": "浏览器需要准备或修复",
    "sandboxUnavailable": "无系统沙箱",
    "readOnly": "需要具有实例设置写入权限的操作员重新检查能力。",
    "details": "诊断详情",

    "title": "执行环境",
    "core": "核心运行时",
    "coreHelp": "Perdura 运行 Agent 所必需的部分。",
    "browser": "浏览器（可选）",
    "browserHelp": "让 Perdura 能打开并阅读网页；没有它其他功能照常可用。",
    "sandbox": "进程隔离",
    "sandboxHelp": "把 Perdura 运行的命令限制在工作区内，而不是整台电脑。",
    "checking": "正在检查…",
    "recheck": "重新检查",
    "measured": "上次检查：{time}",
    "unavailable": "不可用",
    "unchecked": "尚未检查",
    "administrator": "系统准备需要管理员权限（sudo）。请在主机终端运行此命令。",
    "copy": "复制命令",
    "copied": "已复制"
},
  "firstRun": {
    "connectLead": "连接一个模型",
    "useApiKey": "使用 API 密钥", // pragma: allowlist secret
    "back": "返回",
    "languageLabel": "显示语言"
  },
  "setupDemoPage": {
    "statusChecking": "正在检查设置状态",
    "statusCheckFailed": "无法确认初始化状态，请重试连接检查。",
    "verifyingSavedDefault": "正在检查已保存的默认模型"
  },
  "setupEntryBlock": {
    "rowLabel": "首次设置",
    "reopenButton": "重新打开"
  }
} as const satisfies CatalogShape<typeof setup>;
