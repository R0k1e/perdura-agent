import { useEffect, useRef } from "react";

// Persists unsaved changes the moment they are committed, instead of only when the
// component unmounts. `commitSignal` is a monotonically increasing counter the caller
// bumps whenever a field is committed: text/number inputs commit on blur, discrete
// controls (select/checkbox/toggle) commit on change, and list add/remove commit
// immediately. Every bump triggers `save()` while `dirty`.
//
// Two safety nets cover commits that never happen: `save()` also fires when the tab
// becomes hidden (`visibilitychange` — covers closing the page, switching tab, or
// backgrounding the app while an input still holds focus) and when the component
// unmounts (covers switching settings tabs). Latest `dirty`/`save` live in a ref so the
// listener and unmount cleanup always observe the final draft. `save` must surface its
// own errors — by the time these nets fire there may be no UI left to show a message.
export function useAutoSave(commitSignal: number, dirty: boolean, save: () => void): void {
  const stateRef = useRef({ dirty, save });
  stateRef.current = { dirty, save };

  const lastCommitRef = useRef(commitSignal);
  useEffect(() => {
    if (commitSignal === lastCommitRef.current) {
      return;
    }
    lastCommitRef.current = commitSignal;
    if (stateRef.current.dirty) {
      stateRef.current.save();
    }
  }, [commitSignal]);

  useEffect(() => {
    function flushOnHidden() {
      if (document.visibilityState === "hidden" && stateRef.current.dirty) {
        stateRef.current.save();
      }
    }
    document.addEventListener("visibilitychange", flushOnHidden);
    return () => {
      document.removeEventListener("visibilitychange", flushOnHidden);
      if (stateRef.current.dirty) {
        stateRef.current.save();
      }
    };
  }, []);
}
