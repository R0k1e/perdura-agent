import { useLayoutEffect, useRef, useState } from "react";
import { flushSync } from "react-dom";

function prefersReducedMotion(): boolean {
  return window.matchMedia("(prefers-reduced-motion: reduce)").matches;
}

/** Without the View Transition API Home simply fades in, at the token's pace. */
function fadeInHomeContent(): void {
  const content = document.querySelector(".personal-product-content");
  const duration = parseFloat(getComputedStyle(document.documentElement).getPropertyValue("--dur-moderate")) * 1000;
  const easing = getComputedStyle(document.documentElement).getPropertyValue("--ease");
  content?.animate([{ opacity: 0 }, { opacity: 1 }], { duration, easing });
}

/**
 * The first-use state Home shows. It follows `firstUse` directly, except on the
 * one edge where a workspace appears while Home is open: there the switch is
 * animated, and `onSwitch` runs inside the same update. Navigation and refetches
 * never reach that edge.
 */
export function useHomeSwitch(firstUse: boolean, workspaceAppeared: boolean, onSwitch: () => void): boolean {
  const [shown, setShown] = useState(firstUse);
  const switching = useRef(false);
  useLayoutEffect(() => {
    if (shown === firstUse || switching.current) return;
    if (!shown || !workspaceAppeared) {
      setShown(firstUse);
      return;
    }
    const commit = () => {
      onSwitch();
      setShown(false);
    };
    if (prefersReducedMotion()) {
      commit();
      return;
    }
    if (document.startViewTransition === undefined) {
      commit();
      requestAnimationFrame(fadeInHomeContent);
      return;
    }
    switching.current = true;
    const transition = document.startViewTransition(() => flushSync(commit));
    void transition.finished.finally(() => { switching.current = false; });
  });
  return shown;
}
