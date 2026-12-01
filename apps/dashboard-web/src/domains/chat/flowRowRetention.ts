import { createContext, useContext, useEffect } from "react";

/**
 * How a mounted flow row asks to stay mounted while it is out of view. The
 * flow's window unmounts a row once it leaves the viewport and its overscan,
 * and a row the reader is in the middle of using must not lose what they put
 * into it (LCR-A-ROW-IN-USE-STAYS-MOUNTED). The window binds one callback per row;
 * outside a window there is nothing to keep and the value is `null`.
 */
export const FlowRowRetentionContext = createContext<((retained: boolean) => void) | null>(null);

/** Keeps the row this component is drawn in mounted while `retained` holds. */
export function useRetainFlowRowWhile(retained: boolean): void {
  const retain = useContext(FlowRowRetentionContext);
  useEffect(() => {
    if (retain === null || !retained) {
      return undefined;
    }
    retain(true);
    return () => retain(false);
  }, [retain, retained]);
}
