// The one node that says a flow row goes somewhere.
//
// A row is activatable exactly when `flowRowDestination` (flowRow.ts) named a
// destination for it and the host can reach one; every such row renders this
// and no other row renders anything in its place. Absence of this node is the
// state for a row that goes nowhere — there is no disabled control and no
// explanatory line, because nothing was ever attempted.
//
// It is always in the DOM so assistive technology reaches it; the stylesheet
// (`.fgo`, styles/domains/chat.css) reveals it on the owning control's hover and
// keyboard focus. Only the wording differs by kind, so only the wording is a
// parameter.
export function FlowRowAffordance({ label }: { label: string }) {
  return (
    <span className="fgo" data-flow-row-affordance="true">
      {label}
    </span>
  );
}
