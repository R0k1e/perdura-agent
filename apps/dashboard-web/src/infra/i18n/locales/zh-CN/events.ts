import type { CatalogShape } from "@/infra/i18n/catalog";
import { events } from "@/infra/i18n/domains/events";

export const zhCNEvents = {
  triggers: {unreadable: "已损坏的触发器", unreadableBody: "它的存储记录无法读取（{record}）。它不会运行，也无法恢复。请移除后让 Perdura 重新设置。", remove: "移除", removePrompt: "移除这个已损坏的触发器？", removeConsequence: "它会被删除，以前的运行记录会保留。", createdByAgent: "想加规则，直接在对话里告诉它，比如“每天 8 点提醒我”。", details: "详情", emptyTitle: "还没有自动运行", emptyBody: "在对话里告诉 Perdura，比如“每天 8 点提醒我”，规则就会出现在这里。"},
  "row": {
    "cancelConfirmPrompt": "停止此触发器？",
    "confirmCancel": "停止触发器",
    "viewRecords": "查看执行记录",
    "stopTrigger": "停止此触发器",
    "resume": "恢复"
  },
  "cancel": {
    "confirmConsequence": "停止后不会再次触发，且无法恢复此触发器。已有记录会保留。"
  },
  "commands": {
    "counts": "运行 {attempts} 次 · 跳过 {skipped} 次",
    "latest": "最近一次命令于 {at} 运行",
    "exit": "最近一次命令于 {at} 运行 · 退出码 {code}",
  },
  "fireTimeline": {
    "empty": "暂无触发记录。",
    "outcomeSucceeded": "成功",
    "outcomeFailed": "失败",
    "outcomeRejected": "已跳过",
    "outcomeUnsettled": "结果未确认",
    "outcomeUnreadable": "无法读取",
    "unreadable": "这条记录已损坏：{record}",
    "agentWoken": "已用事件唤醒 Agent",
    "codeSettled": "函数已完成",
    "codeFailed": "函数失败：{error}",
    "codeRunning": "函数运行中",
    "webhookSummary": "投递到 {endpoint} · {eventName} · {headers} 个请求头 · {characters} 个字符",
    "fileSummary": "{change} · {path}",
    "timerSummary": "计划 {schedule} · 第 {ordinal} 次触发"
  },
  "payload": {
    "defaultTitle": "载荷",
    "truncated": "… 还记录了 {omitted} 个字符，未显示",
    "unavailable": "这条记录无法以文本呈现。"
  },
  interval: {
    hours: { one: "{count} 小时", other: "{count} 小时" },
    minutes: { one: "{count} 分钟", other: "{count} 分钟" },
    seconds: { one: "{count} 秒", other: "{count} 秒" },
  },
  "source": {
    "workItemEnds": "计划项 {id} 结束时",
    "every": "每 {interval}",
    "cronNext": "按计划触发 · 下次 {at}",
    "cronScheduled": "按计划触发",
    "after": "一次性，注册后延迟 {delay}",
    "at": "一次性，于 {at}",
    "unscheduled": "未设置排程",
    "fileHeadline": "{paths} — {changes}",
    "morePaths": "另有 {count} 个",
    "fireAtLabel": "触发时刻",
    "cronLabel": "cron 表达式",
    "timezoneLabel": "时区",
    "intervalLabel": "间隔",
    "fireLimitLabel": "触发次数上限",
    "delayLabel": "生效后延迟",
    "pathsLabel": "监听路径",
    "changesLabel": "变更类型",
    "subdirectoriesLabel": "子目录",
    "subdirectoriesIncluded": "包含",
    "subdirectoriesExcluded": "不包含",
    "conditionLabel": "仅当",
    "messageHeadline": "收到匹配的消息时",
    "channelLabel": "频道",
    "senderLabel": "发送者",
    "replyToLabel": "回复的消息"
  },
  "action": {
    "wakeHeadline": "用事件唤醒 Agent",
    "unreadable": "存储的函数已损坏：{record}",
    "functionLabel": "函数",
    "notifyLabel": "通知 Agent",
  },
  "notify": {
    "always": "每次运行后",
    "on_failure": "运行失败时",
    "never": "从不"
  },
  "sourceKind": {
    "timer": "定时",
    "webhook": "Webhook",
    "file": "文件",
    "workItem": "计划项",
    "message": "消息"
  },
  "subscriptionStatus": {
    "active": "已启用",
    "paused": "已暂停",
    "exhausted": "已达触发上限",
    "oneShotFired": "已触发",
    "cancelled": "已停止"
  },
  "pauseReason": {
    "consecutive_failures": "连续多次运行失败，已暂停",
    "outcome_unknown": "上次运行结果未知，已暂停",
    "record_unreadable": "所需的存储记录已损坏，已暂停",
    "withError": "{reason}：{error}"
  },
  "recentRuns": {
    "title": "最近运行",
    "empty": "还没有运行记录。"
  },
  "overview": {
    "nextFireAt": "下次 {at}",
  },
  "detail": {
    "schedule": "执行安排",
    "action": "执行内容",
    "execution": "执行记录",
    "inZone": "时区 {name}",
    "nextFire": "下次触发",
    "sourceRecord": "高级信息",
    "fullAction": "查看完整内容",
    "collapseAction": "收起",
    "eventId": "事件标识",
    "registeredAt": "注册时间",
    "sourceRuntime": "触发来源状态",
    "rawInterval": "间隔（秒）",
    "rawDelay": "延迟（秒）"
  }
} as const satisfies CatalogShape<typeof events>;
