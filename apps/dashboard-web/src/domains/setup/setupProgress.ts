/**
 * Where first-run Setup stood in this browser tab, so a reload resumes there:
 * the API key form, or a chosen subscription with its model. Only navigation is
 * kept; nothing typed and no credential. It is cleared when Setup completes.
 */
const STORAGE_KEY = "perdura.setup-progress";

export type SetupProgress = Readonly<{
  apiKeyScreen: boolean;
  provider: string | null;
  model: string | null;
}>;

export const SETUP_PICKER: SetupProgress = { apiKeyScreen: false, provider: null, model: null };

export function readSetupProgress(): SetupProgress {
  try {
    const value: unknown = JSON.parse(window.sessionStorage.getItem(STORAGE_KEY) ?? "null");
    if (typeof value === "object" && value !== null) {
      const record = value as Record<string, unknown>;
      return {
        apiKeyScreen: record.apiKeyScreen === true,
        provider: typeof record.provider === "string" ? record.provider : null,
        model: typeof record.model === "string" ? record.model : null,
      };
    }
  } catch { /* An unreadable value is the provider picker. */ }
  return SETUP_PICKER;
}

export function writeSetupProgress(progress: SetupProgress): void {
  try {
    if (progress === SETUP_PICKER || (!progress.apiKeyScreen && progress.provider === null)) window.sessionStorage.removeItem(STORAGE_KEY);
    else window.sessionStorage.setItem(STORAGE_KEY, JSON.stringify(progress));
  } catch { /* A refused write only loses the resume point. */ }
}
