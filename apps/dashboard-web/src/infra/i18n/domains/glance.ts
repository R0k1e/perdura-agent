// UI copy for the glance domain — the briefing that is this Dashboard's home
// page. Keep keys grouped by component/section; values are plain strings with
// {param} placeholders (no concatenation) — see infra/i18n/t.ts.
//
// The briefing renders exactly three sections, in this order: needs-you,
// since-you-last-looked, and Jobs — sharing one section-head shape (`sections`
// below), a quiet label and a count. It carries no window control, count
// strip or headline sentence: the briefing has one window, the reader's own
// watermark.
export const glance = {
} as const;
