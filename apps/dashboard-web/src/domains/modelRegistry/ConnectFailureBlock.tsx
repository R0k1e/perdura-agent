import { ModelFailureDetails } from "@/infra/platform/failurePresentation";
import type { ConnectFailure } from "./modelConnect";

/** A failed connect under its form or choice: what happened, what to do next, then the evidence. */
export function ConnectFailureBlock({ failure }: { failure: ConnectFailure }) {
  return <div className="model-connect-failure-block">
    <p className="model-connect-failure" role="alert">{failure.line}</p>
    {failure.action === null ? null : <p className="model-connect-next-step">{failure.action}</p>}
    {failure.details === null ? null : <ModelFailureDetails failure={failure.details} />}
  </div>;
}
