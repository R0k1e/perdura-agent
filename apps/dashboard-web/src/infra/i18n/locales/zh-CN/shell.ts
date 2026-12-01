import type { CatalogShape } from "@/infra/i18n/catalog";
import { shell } from "@/infra/i18n/domains/shell";

export const zhCNShell = {
  "panelColumn": {
    "valuesEmpty": "这个 Run 还没有任何 Variable。",
    "functionsEmpty": "这个 Run 还没有任何函数。",
  },
  "noticeOverlay": {
    "dismissNotice": "关闭通知"
  },
  "liveConnection": {
    "reconnecting": "与 Perdura 的实时连接断开了，正在重新连接；连上后页面会立即更新。",
    "stopped": "与 Perdura 的实时连接已停止。{reason}重新连接之前，页面不会更新。",
    "reconnect": "重新连接",
    "stoppedShort": "实时连接已停止"
  },
  "sandboxNotice": {
    "enableWithSudo": "此机器上的任务未在沙箱中运行。在 Perdura 目录运行以下命令（需要 sudo），然后重启 Perdura 即可启用：",
    "enable": "此机器上的任务未在沙箱中运行。在 Perdura 目录运行以下命令，然后重启 Perdura 即可启用：",
    "fullAccess": "完全访问不使用操作系统沙箱。",
    "degraded": "无系统沙箱",
    "noSystemSandbox": "无系统沙箱",
    "copy": "复制",
    "copied": "已复制"
  },
  "overlayStack": {
    "setupAriaLabel": "设置面板",
    "closeSetup": "关闭设置"
  },
  "productUpdateDialog": {
    "title": "产品更新",
    "currentLabel": "当前版本",
    "latestLabel": "最新版本",
    "backendLabel": "后端",
    "openUpgradeLink": "打开升级页面",
    "primaryCommandLabel": "主命令"
  },
  "sidebarNav": {
    localConnection: "本地",
    personalSpace: "个人空间",
    connectionUnknown: "状态未知",
    "brandName": "Perdura",
    "instanceStatusConnected": "已连接",
    "limitsLabel": "额度",
    "connectionSettings": "{connection} · {status}。打开设置",
    "limitsRefreshFailed": "刷新失败，显示上次额度。",
    "limitsLoading": "正在读取额度…",
    "limitsUnsupported": "此服务商不支持读取额度。",
    "limitsNeedSetup": "配置模型访问后可查看额度。",
    "limitsUnavailable": "额度暂不可用，请尝试刷新。",
    "limitsRemaining": "剩余 {percent}%",
    "limitsMeter": "默认模型{window}剩余额度",
    "instanceStatusNotRunning": "无响应",
  }
} as const satisfies CatalogShape<typeof shell>;
