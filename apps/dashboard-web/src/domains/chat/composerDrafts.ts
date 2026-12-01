/**
 * Unsent composer text, kept per conversation in this browser so switching,
 * navigating, closing the chat or reloading never loses it. Only text is kept;
 * attachments stay with the mounted composer.
 */
const STORAGE_KEY = "perdura.chat-drafts";

function readDrafts(): Record<string, string> {
  try {
    const value: unknown = JSON.parse(window.localStorage.getItem(STORAGE_KEY) ?? "null");
    if (typeof value === "object" && value !== null && "version" in value && value.version === 1 && "drafts" in value && typeof value.drafts === "object" && value.drafts !== null) {
      return Object.fromEntries(Object.entries(value.drafts).filter((entry): entry is [string, string] => typeof entry[1] === "string"));
    }
  } catch { /* An unreadable value holds no drafts. */ }
  return {};
}

export function readComposerDraft(scope: string): string {
  if (scope === "" || typeof window === "undefined") return "";
  return readDrafts()[scope] ?? "";
}

export function writeComposerDraft(scope: string, text: string): void {
  if (scope === "" || typeof window === "undefined") return;
  const drafts = readDrafts();
  if (text === "") {
    if (!(scope in drafts)) return;
    delete drafts[scope];
  } else drafts[scope] = text;
  try { window.localStorage.setItem(STORAGE_KEY, JSON.stringify({ version: 1, drafts })); } catch { /* A refused write keeps the live draft. */ }
}
