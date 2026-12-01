import { CaretLeft, CaretRight } from "@phosphor-icons/react";
import { Fragment, useState, type ReactNode } from "react";
import type { DashboardContextRequestViewOutput } from "@/generated/ui/schemas";
import { t } from "@/infra/i18n/t";
import { Button } from "@/primitives/Button";
import { Inline } from "@/primitives/StyleUtilities";

type Request = Pick<DashboardContextRequestViewOutput, "context_id" | "channel_id" | "message_id">;
const keyOf = (request: Request) => JSON.stringify([request.context_id, request.channel_id, request.message_id]);

export function PendingDecisionPager<T extends Request>({ requests, children }: {
  requests: readonly T[];
  children: (request: T) => ReactNode;
}) {
  const [selection, setSelection] = useState({ key: "", index: 0 });
  const count = requests.length;
  if (count === 0) return null;
  const selectedIndex = requests.findIndex(request => keyOf(request) === selection.key);
  // After an answer, its successor slides into this slot. At the end, return to the first.
  const index = selectedIndex === -1 ? selection.index % count : selectedIndex;
  const selected = requests[index];
  const key = keyOf(selected);
  if (key !== selection.key || index !== selection.index) setSelection({ key, index });
  const move = (direction: number) => {
    const next = (index + direction + count) % count;
    setSelection({ key: keyOf(requests[next]), index: next });
  };

  return <div className="pending-decision-pager">
    {count > 1 ? <Inline align="center" justify="end" gap="tight" className="pending-decision-controls">
      <Button variant="icon" aria-label={t("personal.openRequests.previous")} onClick={() => move(-1)}><CaretLeft size={16} aria-hidden="true" /></Button>
      <span role="status">{t("personal.openRequests.position", { current: index + 1, count })}</span>
      <Button variant="icon" aria-label={t("personal.openRequests.next")} onClick={() => move(1)}><CaretRight size={16} aria-hidden="true" /></Button>
    </Inline> : null}
    <Fragment key={key}>{children(selected)}</Fragment>
  </div>;
}
