import type { CatalogShape } from "@/infra/i18n/catalog";
import { modelRegistry } from "@/infra/i18n/domains/modelRegistry";

export const zhCNModelRegistry = {
  "connect": {
    "modelLabel": "模型",
    "modelHelp": "发送给服务商 API 的模型名称，须与服务商模型列表中的写法完全一致。",
    "connect": "连接",
    "connecting": "正在连接",
    "incomplete": "请填写模型和 API 密钥", // pragma: allowlist secret
    "providerDefaultAddress": "服务商默认地址",
    "apiBaseExample": {
      "openai": "例如 https://openrouter.ai/api/v1",
      "responses": "例如 https://openrouter.ai/api/v1",
      "anthropic": "例如 https://api.anthropic.com"
    },
    "apiBaseHint": {
      "openai": "需包含版本路径，例如 /v1。留空则使用 OpenAI。",
      "responses": "需包含版本路径，例如 /v1。留空则使用 OpenAI。",
      "anthropic": "不要包含 /v1。留空则使用 Anthropic。"
    }
  },
  "subscriptionImport": {
    "continueWith": "继续使用 {label}",
    "recheckSubscriptions": "重新检查订阅",
    "unavailableReason": {
      "authentication_failed": "本地登录已失效，请重新登录后再检查。",
      "network": "无法连接模型服务商，请检查网络后再检查。",
      "other": "此订阅暂时不可用。",
    },
    "signedInHere": "本机已登录",
    "notChecked": "尚未检查",
    "ariaLabel": "本地订阅发现",
    "heading": "本机可用",
    "searching": "正在查找本地订阅…",
    "noneFound": "未发现本地订阅。",
    "recheck": "重新检查",
    "codexLabel": "Codex 订阅",
    "claudeCodeLabel": "Claude Code 订阅",
    "noModelsAvailable": "{provider} 当前没有可用模型。",
    "notAvailable": "{provider} 订阅尚不可导入。",
    "chooseModel": "选择模型",
    "start": "开始使用",
    "chooseAnother": "换一个"
  },
  "editor": {
    "addModel": "添加模型",
    "emptySelectionTitle": "选择一个模型条目。",
    "emptySelectionDetail": "从左侧选择已注册的模型以编辑其配置。",
    "selectProviderPlaceholder": "选择模型服务商",
    "providerGroupApiKey": "API 密钥", // pragma: allowlist secret
    "providerGroupSubscription": "订阅",
    "noProvidersConfigured": "尚未配置任何模型服务商。",
    "defaultBadge": "默认",
    "inputTypesLabel": "输入类型",
    "authLabel": "认证",
    "signedIn": "✓ 已登录",
    "addParameter": "添加参数",
    "apiKeyPaste": "粘贴 API 密钥", // pragma: allowlist secret
    "advancedSettings": "高级设置",
    "modelIdLabel": "模型 ID",
    "modelNameAriaLabel": "模型名称",
    "modelNamePlaceholder": "服务商 API 要求的确切模型名称",
    "modelNameToggle": "显示模型列表",
    "modelNameLoading": "正在加载模型…",
    "modelNameEmpty": "没有找到模型，可直接输入模型名称使用。",
    "modelNameUseCustom": "使用 “{value}”",
    "modelIdHelp": "Perdura 为这条记录起的名称，用于把它设为默认模型，以及在命令行和 SDK 中指代它；它不会发送给服务商。除非需要，否则保持不变。",
    "authFileHelp": "留空即使用本机已登录的账号。只有要用另一个账号或令牌文件时才填写；指定的文件需要由对应的命令行工具保持登录，Perdura 不会刷新它。路径在运行 Perdura 的电脑上。",
    "priceHelp": "用于估算花费；0 表示不估算。",
    "providerLabel": "模型服务商",
    "apiBaseLabel": "API 基础 URL",
    "apiBasePlaceholder": "模型服务商 API 基础 URL",
    "apiBaseDefaultHint": "默认值：{apiBase}",
    "apiKeyLabel": "API 密钥", // pragma: allowlist secret
    "apiKeyPlaceholder": "留空以保留当前密钥",
    "authFileLabel": "身份验证文件",
    "authFilePlaceholder": "可选的身份验证文件路径",
    "authFilePlaceholderKeychain": "本机 Claude Code 登录（钥匙串）",
    "priceAutomatic": "按内置价格表自动计算",
    "priceUnknown": "花费未知",
    "priceEstimated": "按等价 API 价格估算，可修改",
    "priceNotEstimated": "不估算花费",
    "pricingHeading": "价格 / 1M",
    "contextWindowLabel": "上下文窗口",
    "reasoningEffortLabel": "推理强度",
    "supportsImageInputLabel": "图像",
    "supportsPdfInputLabel": "PDF",
    "supportsAudioInputLabel": "音频",
    "supportsVideoInputLabel": "视频",
    "capabilityUnspecified": "未说明",
    "capabilityYes": "是",
    "capabilityNo": "否",
    "capabilityUnspecifiedHint": "未说明则遵循模型服务商自己的能力表。",
    "reasoningEffortDefault": "服务商默认",
    "reasoningEffortDiscovering": "正在检测模型服务商能力…",
    "reasoningEffortUnavailable": "该模型没有报告推理能力。",
    "reasoningEffortModelNotFound": "模型服务商返回的模型列表中没有此模型。",
    "discoveryConfigurationError": "尚未配置本地登录。",
    "discoveryAuthError": "本地登录已失效：{error}",
    "discoveryNetworkError": "无法连接模型服务商：{error}",
    "discoveryUnavailableError": "模型服务商目录不可用：{error}",
    "inputPriceLabel": "输入/1M",
    "outputPriceLabel": "输出/1M",
    "streamResponsesLabel": "流式响应",
    "argumentsHeading": "请求参数",
    "argumentsHint": "可选的模型服务商请求参数，例如最大 Token 数 → 8192。",
    "testing": "正在测试…",
    "deleteSelectedConfirmTitle": "删除所选模型？",
    "deleteSelectedConfirmDetail": "将永久删除：{models}。此操作无法撤销。",
    "deleteSelectedConfirmButton": "删除模型"
  },
  "providerTest": {
    passed: "✓ 连接正常", "failed": "此模型未通过测试。",
    "failure": {
      "authentication_failed": "模型服务商未接受此凭据。",
      "timeout": "模型服务商响应超时。",
      "rate_limited": "模型服务商正在限制请求，或此账户额度已用完。",
      "transport_failed": "无法连接到模型服务商。",
      "invalid_response": "无法读取模型服务商返回的内容。",
      "empty_completion": "模型服务商返回了空内容。",
      "invalid_configuration": "模型服务商拒绝了这次请求。",
      "client_outdated": "模型服务商需要更新版本的 Perdura 才能使用此模型。",
      "unavailable": "模型服务商暂时不可用。",
      "context_overflow": "测试消息超出此模型的上下文窗口。"
    },
    "action": {
      "authentication_failed": "请检查 API 密钥后重新测试。",
      "timeout": "请重试，或检查 API 基础 URL。",
      "rate_limited": "请稍后再试，或检查账户额度后重新测试。",
      "transport_failed": "请检查 API 基础 URL 和网络后重新测试。",
      "invalid_response": "请检查模型服务商和 API 基础 URL 是否与该服务匹配。",
      "empty_completion": "请检查模型名称后重新测试。",
      "invalid_configuration": "请检查模型名称和 API 基础 URL 后重新测试。",
      "client_outdated": "请更新 Perdura 后重新测试。",
      "unavailable": "请稍后再试，或检查模型名称。",
      "context_overflow": "请在高级设置中检查上下文窗口。"
    },
    "subscriptionAction": {
      "authentication_failed": "请在终端重新登录此订阅后重新测试。"
    },
    "refusal": {
      "provider_required": "请选择模型服务商后重新测试。",
      "model_required": "请填写模型名称后重新测试。",
      "auth_mode_unsupported": "此模型服务商不支持这种登录方式。",
      "api_base_unsupported": "此模型服务商不接受自定义 API 基础 URL，请清空后重新测试。",
      "api_key_required": "此模型服务商需要 API 密钥，请填写后重新测试。", // pragma: allowlist secret
      "default_model_missing": "请先选择并保存默认模型。",
      "default_model_incomplete": "已保存的默认模型缺少模型服务商或模型名称，请重新连接。"
    }
  }
} as const satisfies CatalogShape<typeof modelRegistry>;
