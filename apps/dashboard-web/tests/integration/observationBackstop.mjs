/**
 * The bound every browser flow waits under.
 *
 * A flow waits for the state it checks; the wait ends as soon as that state
 * shows. This figure is only a backstop for a page that never gets there, far
 * above what a loaded gate takes, and below the per-test bound of the Python
 * test that runs the flow, so a missing state fails here with the wait that
 * missed it rather than as a killed process.
 */
export const FLOW_OBSERVATION_BACKSTOP_MS = 120_000;

/**
 * Bound every wait a page or browser context starts without its own timeout,
 * navigations included, by the shared backstop instead of Playwright's 30 s.
 * A context's pages inherit it. Returns its argument.
 */
export function underObservationBackstop(target) {
  target.setDefaultTimeout(FLOW_OBSERVATION_BACKSTOP_MS);
  return target;
}
