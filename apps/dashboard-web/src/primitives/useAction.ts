import { useCallback, useState } from "react";

/** One control's action: whether it runs now, and why its last run failed. */
export function useAction() {
  const [busy, setBusy] = useState(false);
  const [failure, setFailure] = useState<unknown>(null);
  const run = useCallback(async (action: () => Promise<unknown>): Promise<void> => {
    setBusy(true);
    setFailure(null);
    try {
      await action();
    } catch (cause) {
      setFailure(cause);
    } finally {
      setBusy(false);
    }
  }, []);
  return { busy, failure, run, setFailure };
}
