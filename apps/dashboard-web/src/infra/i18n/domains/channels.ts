// UI copy for the channels domain. Keep keys grouped by component/section; values are
// plain strings with {param} placeholders (no concatenation) — see infra/i18n/t.ts.
export const channels = {
  rail: {
    empty: "No conversation yet",
    emptyBody: "Messages with Perdura in this workspace appear here.",
  },
  detail: {
    noMessages: "No messages yet",
    noMessagesBody: "Write below to start the conversation.",
  },
} as const;
