import type { CatalogShape } from "@/infra/i18n/catalog";
import { settings } from "@/infra/i18n/domains/settings";

export const zhCNSettings = {
  "language": {
    "rowLabel": "显示语言",
    "selectAriaLabel": "显示语言"
  },
  "builtIn": {
    "surfaces": {
      "connection": "连接",
      "general": "常规",
      "permissions": "权限",
      "execution": "执行",
      "models": "模型",
      "secrets": "密钥" // pragma: allowlist secret
    },
    "groups": {
      "diagnosticsCapture": "诊断记录",
      "setupEntry": "首次运行",
      "productUpdates": "更新",
      "connections": "连接",
      "profile": "配置概览",
      "notificationPreferences": "通知偏好",
      "systemPaths": "路径",
      "inference": "模型调用",
      "context": "上下文与重试",
      "subagents": "子 Agent",
      "policy": "权限",
      "defaultModel": "默认模型",
      "modelRegistry": "模型注册表",
      "addSecret": "添加密钥", // pragma: allowlist secret
      "storedSecrets": "已存储的密钥" // pragma: allowlist secret
    },
    "fields": {
      "diagnosticsTraceEnabled": {"title": "记录执行追踪", "description": ""},
      "diagnosticsRetentionMaxTraces": {"title": "保留追踪数量", "description": ""},
      "diagnosticsRetentionMaxDiagnostics": {"title": "保留诊断记录数量", "description": ""},
      "diagnosticsEvaluationPreset": {"title": "评估记录", "description": "为评估采集额外的诊断记录。"},
      "userTimezone": {
        "title": "时区",
        "description": ""
      },
      "interactionPopup": {
        "title": "系统通知",
        "description": "Perdura 需要你决定或发来提醒时发送通知。"
      },
      "interactionSound": {
        "title": "通知提示音",
        "description": ""
      },
      "defaultModel": {
        "title": "默认模型",
        "description": ""
      },
      "modelRegistry": {
        "title": "模型注册表",
        "description": ""
      },
      "temperature": {
        "title": "回答变化程度",
        "description": "越低越稳定，越高变化越多。0 表示尽量给出最可能的回答，实际效果取决于模型服务商。"
      },
      "seed": {
        "title": "随机种子",
        "description": "固定后同样的输入更容易得到同样的输出。不是所有模型都支持。"
      },
      "contextBudgetMeasuredFactor": {
        "title": "上下文预算（实测）",
        "description": "实测输入达到上下文窗口的此比例时压缩历史。"
      },
      "contextBudgetEstimatedFactor": {
        "title": "上下文预算（预估）",
        "description": "预计输入达到上下文窗口的此比例时压缩历史。"
      },
      "observationWindow": {
        "title": "整理后保留的近期轮数",
        "description": "在提示中保留近期输入、模型回答和记录的观察；保留越多，占用上下文越多。"
      },
      "observationWindowCeiling": {
        "title": "近期记录整理阈值",
        "description": "超过此轮数后缩减到保留轮数；上下文空间不足时也会提前整理。"
      },
      "retryPolicy": {
        "title": "重试",
        "description": ""
      },
      "sandbox": {
        "title": "沙箱",
        "description": "一次运行的文件系统边界。"
      },
      "approval": {
        "title": "审批",
        "description": "离开沙箱时询问，或直接拒绝。"
      },
      "network": {
        "title": "网络",
        "description": "关闭后，网络算作离开沙箱，并遵循审批策略。"
      },
      "subagentsEnabled": {
        "title": "允许创建子 Agent",
        "description": "关闭后隐藏创建子 Agent 的入口，已有子 Agent 仍可联系和管理。"
      },
      "alwaysAllow": {
        "title": "始终允许",
        "description": "两种审批策略下都允许的离开。"
      },
      "secretLocators": {
        "title": "密钥定位器",
        "description": ""
      },
      "repoRoot": {
        "title": "仓库根目录",
        "description": ""
      },
      "instanceDirectory": {
        "title": "实例目录",
        "description": ""
      },
      "configPath": {
        "title": "配置路径",
        "description": ""
      }
    }
  },
  notificationPermission: {
    "arrival": {
      "prompt": "有请求需要你处理，但尚未允许系统通知。请在设置中允许。",
      "denied": "有请求需要你处理，但系统通知已被阻止。请在设置中允许。",
      "unavailable": "有请求需要你处理，但此处无法使用系统通知。",
    },
  },
  "notificationCapability": {
    unavailable: "当前无法使用通知。请通过支持通知的浏览器以 HTTPS 或 localhost 打开，或检查设备设置。",
    rowLabel: "通知",
    stillBlocked: "仍被阻止",
    authorize: "开启",
    recheck: "重新检查",
    recovery: {
      browser: "浏览器已阻止通知。请在网站设置中允许，再重新检查。",
      safari: "在 Safari → 设置 → 网站 → 通知中允许此网站，然后重新检查。",
      macos: "在系统设置 → 通知中允许 Perdura，然后重新检查。",
      android: "在设置 → 应用 → Perdura → 通知中允许通知，然后重新检查。",
      ios: "在设置 → 通知中允许 Perdura，然后重新检查。",
      native: "在设备的通知设置中允许 Perdura，然后重新检查。",
    },
    "readFailed": "无法读取通知功能状态。",
    "soundPreviewFailed": "无法预览通知提示音。",
    "openSettings": "打开系统通知设置",
    "openSettingsOpened": "系统通知设置已打开。请选择 Perdura，再重新检查通知功能。",
    "openSettingsFailed": "无法打开通知设置。请按下面的步骤操作，然后重新检查权限。",
    "openSettingsUnsupported": "此处无法打开通知设置。请按下面的步骤操作，然后重新检查权限。"
  },
  "fieldMetadata": {
    "builtinDefaults": "内置默认值",
    "scopeSource": "{source}作用域",
    "setAtScope": "在此作用域内设置",
    "useBuiltinDefault": "使用内置默认值",
    "inheritParent": "从父作用域继承"
  },
  "backendSection": {
    "connections": {
      details: "地址与诊断",
      "localAddress": "本机地址",
      "active": "当前使用",
      "useBackend": "使用此后端",
      "addBackendLabel": "远程地址",
      "addBackend": "添加后端",
      "validating": "正在验证…",
      "remove": "移除",
      "removeBackend": "移除后端 {label}",
      "empty": "尚未连接后端。",
      "statusChecking": "检查中",
      "statusUnreachable": "无法到达",
      "statusCheckFailed": "检查失败",
      "statusUnknown": "未知",
      "statusHealthy": "正常",
      "statusDegraded": "降级",
      "statusFailed": "检查失败",
    },
    "access": {
      "groupTitle": "访问范围",
      "publicUrl": "公网地址",
      "copy": "复制",
      "copied": "已复制",
      "runCommand": "运行",
      "scanThenAllow": "用手机扫码，然后在这台电脑上允许",
      "qrLifetime": "二维码 10 分钟内有效。",
      "pendingHeading": "等待允许",
      "pendingSource": "来自 {address}",
      "pairedDevice": "此设备已获授权。",
      "scopeAriaLabel": "访问作用域",
      "localOnlyTitle": "仅本机",
      "localOnlyDetail": "仅此设备",
      "remoteTitle": "随处访问",
      "remoteDetail": "手机 / 外部网络",
      "signedInAsLabel": "已登录账号",
      "recheck": "重新检查",
      "checking": "检查中",
      "loadingLabel": "正在加载远程访问状态",
      "working": "处理中…",
      "statusUnavailable": "无法加载服务器远程访问状态。这台电脑可能仍可从公网访问。",
      "hostOutputLabel": "主机输出",
      "actions": {
        "setup": "设置远程访问",
        "login": "开始登录"
      },
      "reasons": {
        "clientNotInstalled": "这台电脑还没装随处访问。",
        "daemonNotRunning": "此主机已安装随处访问，但尚未运行。",
        "deviceNotSignedIn": "此主机尚未登录随处访问。",
        "daemonReady": "Tailscale 正在运行。选择“随处访问”以开启远程访问。",
        "funnelAuthorizationRequired": "请先用该链接授权 HTTPS，然后重新开启随处访问。",
        "deviceAuthorizationRequired": "请用登录链接授权此设备。",
        "loginStartFailed": "无法在此主机上启动随处访问登录。",
        "loginFailed": "此主机上的随处访问登录失败。",
        "funnelPortConflict": "HTTPS 端口已被另一个目标占用。",
        "funnelStatusUnavailable": "无法读取随处访问状态。",
        "funnelStatusMalformed": "Tailscale 返回的访问状态无效。",
        "funnelCommandFailed": "开启随处访问失败。",
        "funnelOriginNotReady": "正在开启公网入口，首次可能需要 1 分钟…",
        "funnelOriginTimeout": "公网入口仍未就绪，请检查网络后重试。",
        "funnelClosingUnconfirmed": "尚未确认公网访问已关闭，这台电脑可能仍可从公网访问。Perdura 会继续尝试关闭。"
      },
      "maybePublic": "这台电脑可能仍可从互联网访问。请选择“仅本机”尝试关闭远程访问，然后点击“重新检查”。",
      "publicUnconfirmed": "这台电脑可能仍可从互联网访问。请在 Tailscale 中检查映射，然后点击“重新检查”。",
      "connectAnotherDevice": "连接新设备",
      "openDashboardQr": "打开 Perdura Dashboard",
      "pairingCodeLabel": "配对码 {code}",
      "pairingQuestion": "手机上显示的是这个配对码吗？",
      "pendingTitle": "允许这台设备吗？",
      "allowDevice": "允许",
      "denyDevice": "拒绝",
      "pairedAt": "配对时间",
      "requestedAt": "请求时间",
      "lastSeen": "最近认证",
      "deviceName": "设备名称",
      "renameDevice": "重命名",
      "saveName": "保存",
      "cancelRename": "取消",
      "devicesLoading": "正在加载已授权设备…",
      "devicesUnavailable": "无法读取已授权设备，请重新检查连接。",
      "currentDevice": "此设备",
      "devicesTitle": "已授权设备",
      "revokeDevice": "撤销",
      "noDevices": "暂无"
    },
    "updates": {
      "versionLabel": "版本",
      "backendVersion": "后端 {version}",
      "recheck": "检查更新",
      "checking": "正在检查…",
      "loadingLabel": "正在检查更新"
    },
    "guidedUpdates": {
      "unavailableDetail": "产品更新摘要在此运行时不可用。",
      "openGuide": "打开更新指南"
    }
  },
  "modelsSection": {

    "modelsHeading": "模型",
    "addShort": "添加",
    "addLead": "用 API 密钥或订阅连接",
    "setDefault": "设为默认",
    "testModel": "测试",
    "moreActions": "更多操作",
    "duplicateModel": "复制为新模型",
    "deleteModel": "删除",
    "credentialSource": "API 密钥",
    "alertThresholdBefore": "达到",
    "alertThresholdAfter": "% 时提醒",
    "alertThresholdInputAriaLabel": "提醒阈值百分比",
    "alertAt": "达到 {percent}% 时提醒",
    "editThreshold": "修改",
    "alertThresholdHelp": "当用量达到套餐配额的这个百分比时，侧栏的状态行会变为警示状态。",

    "saveDefaultFailed": "无法保存默认模型。",
    "saveRegistryFailed": "无法保存模型清单。",
    "duplicateModelIds": "模型 ID 必须是唯一的。",
    "defaultsUnavailable": "默认模型元数据不可用。",
    "scopedUnavailable": "作用域模型设置不可用。",
    "noRegisteredModelsTitle": "没有注册模型。",
    "storedKey": "存储密钥：{ref}",
    "registryUnavailable": "模型注册表元数据不可用。",
    "referencedByDefaultModel": "该模型已设为默认模型。",
    "validation": {
      "addAtLeastOneModel": "保存前至少添加一个模型。",
      "selectDefaultModel": "保存前选择默认模型。",
      "everyModelNeedsId": "每个模型在保存之前都需要一个 ID。",
      "everyModelNeedsName": "每个模型在保存之前都需要一个模型名称。",
      "everyModelNeedsProvider": "保存前必须为每个模型选择模型服务商。",
      "defaultModelMustReferenceConfigured": "默认模型必须引用已配置的模型之一。"
    },
    "accountUsage": {
      limits: "账户限额",
      usage: "账户用量",
      session: "本次时段",
      weekly: "每周",
      weeklyOpus: "每周（Opus）",
      weeklySonnet: "每周（Sonnet）",
      credits: "额度余额",
      unlimited: "不限",
      "unavailableForBackend": "当前后端无法获取模型用量。",
      "notSupported": "当前模型服务商不提供账户用量信息。",
      "unknownProvider": "未知模型服务商",
      "needsSetup": "需要设置",
      "noWindows": "模型服务商未返回账户用量周期。",
      "rateLimited": "用量暂时取不到（请求过于频繁），稍后自动重试。",
      "temporarilyUnavailable": "用量暂时取不到，稍后自动重试。",
      "lastReadAge": "当前显示的是{age}的数据。",
      "unavailable": "不可用",
      "windowShare": "{label} {percent}%",
      "windowRemaining": "{label} 剩余 {percent}%",
      "resetsRelativeTemplate": "{instant}重置",
      "detailFallbackLabel": "详情"
    }
  },
  "secretsSection": {
    "keyAriaLabel": "密钥名称",
    "valueAriaLabel": "密钥值",
    "keyPlaceholder": "OPENAI_API_KEY",
    "valuePlaceholder": "粘贴密钥值",
    "adding": "正在添加…",
    "addSecret": "添加密钥", // pragma: allowlist secret
    "addUnavailableReadOnly": "该配置只读，可以查看密钥绑定状态，但不能修改。",
    "noSecrets": "未配置密钥。", // pragma: allowlist secret
    "configured": "已配置",
    "notSet": "未设置",
    "deleteButton": "删除",
    "disableButton": "在此禁用",
    "inheritButton": "继承",
    "scopedUnavailable": "当前作用域的密钥设置不可用。"
  },
  "scopedSection": {
    "retrySave": "重试保存",
    "reloadSettings": "重新加载设置并放弃草稿",
    "reloadStoredSettings": "重新加载设置",
    "restartRequired": "新值会在下次启动 Perdura 时生效。",
    "restartTag": "重启后生效",
    "saveFailed": "无法保存{label}。",
    "retryControls": {
      "maxAttempts": "最大重试次数",
      "waitMin": "初始等待",
      "waitMax": "最长等待",
      "waitMultiplier": "退避倍数"
    }
  },
  "permissions": {
    "title": "权限",
    "prohibitions": "工作区禁止项",
    "noProhibitions": "此工作区没有生效的禁止项。",
    "localProhibition": "本工作区",
    "inheritedProhibition": "继承自 {workspace}",
    "presets": {
      "auto": "工作区可写",
      "readOnly": "只读",
      "unattended": "无人值守",
      "fullAccess": "完全访问"
    },
    "sandboxLabel": "沙箱",
    "approvalLabel": "审批",
    "sandbox": {
      "readOnly": "只读",
      "workspaceWrite": "工作区可写",
      "fullAccess": "完全访问"
    },
    "approval": {
      "onRequest": "询问",
      "never": "从不询问"
    },
    "network": "网络",
    "networkHelp": "网络关闭后，联网需要授权；没有适用授权时，按当前审批设置询问或直接拒绝。",
    "presetsHelp": "工作区可写：可读取非受保护路径、写入工作区等沙箱可写位置；越界操作没有适用授权时会询问你。只读：可读取非受保护路径；除 Agent 私有目录、临时目录等沙箱可写位置外，写入和其他越界操作没有适用授权时会询问你。无人值守：可读取非受保护路径、写入工作区等沙箱可写位置；越界操作没有适用授权时直接拒绝，不会询问。完全访问：文件读写不受沙箱路径限制；沙箱外运行命令、安装或启用插件、关闭网络后的联网操作，没有适用授权时仍会直接拒绝，不会询问。",
    "alwaysAllow": "已永久允许的操作",
    "alwaysAllowHelp": "在审批卡片上选择“始终允许”的越界操作会列在这里，无论审批策略如何都直接放行，可随时撤销。",
    "alwaysAllowEmpty": "还没有永久允许的操作。",
    "taskPermissions": "本次任务中已允许的操作",
    "taskPermissionsHelp": "在审批卡片上选择“允许，本次任务中不再询问”的越界操作会按打开中的工作区或辅助 Agent 分组列在这里，在对应 Agent 关闭或你撤销前一直有效。",
    "taskPermissionsEmpty": "当前没有仅限单次任务允许的权限。",
    "taskPermissionsLoading": "正在加载任务权限…",
    "taskPermissionsRetry": "重试",
    "taskPermissionsGrantedAt": "于 {time} 允许",
    "taskPermissionsRole": {
      "personal": "主助手",
      "workspace": "工作区",
      "child": "辅助 Agent"
    },
    "taskPermissionsUnavailable": {
      "one": "有 {count} 个 Agent 当前无法读取。",
      "other": "有 {count} 个 Agent 当前无法读取。"
    },
    "taskPermissionsOpening": "{workspace} 仍在打开中，暂时无法读取其任务权限。",
    "taskPermissionsUnreadableContext": "{workspace} 当前无法读取。",
    "escalationKind": {
      "write-outside": "写入工作区外的位置",
      "read-protected": "读取受保护的路径",
      "shell-external": "在沙箱外运行命令",
      "plugin-change": "安装或启用插件",
      "network": "访问网络地址"
    },
    "revoke": "撤销"
  },
  "readOnlySummary": {
    "secretConfigured": "已配置",
    "secretNotConfigured": "未配置"
  },
  "routeView": {
    backToSections: "设置",
    "loadingSettings": "正在加载设置…",
    "settingsLoadError": "当前作用域暂无可显示的设置，工作区可用后会显示在这里。",
    "settingsUnavailable": "设置不可用。",
    "findSectionLabel": "查找设置分区",
    "clearSearch": "清除搜索",
    "searchPlaceholder": "搜索设置",
    "noMatchingSectionsTitle": "没有匹配的设置分区",
    "noMatchingSectionsDetail": "尝试另一个关键字。",
    "sectionsAriaLabel": "设置分区",
    "invalidCatalogGroup": "设置目录组 {kind} 无法在界面 {surface} 中显示。"
  }
} as const satisfies CatalogShape<typeof settings>;
