import { useState } from "react";
import { t } from "@/infra/i18n/t";
import { Button } from "@/primitives/Button";
import { AppDialog } from "@/primitives/dialog/AppDialog";
import { formatAbsoluteInstant } from "@/primitives/timeFormat";
import type { ActivityItem } from "./activityLine";

type RecordedNote = Extract<ActivityItem, { kind: "work_change" }> & { note: string };

export function hasRecordedWorkNote(item: ActivityItem): item is RecordedNote {
  return item.kind === "work_change" && item.message_name === "work.cancelled" && item.note != null && item.note.trim() !== "";
}

/** Keep the original record readable without changing list geometry or treating its note as current state. */
export function useRecordedWorkNote(onOpenRelated: (item: ActivityItem) => void) {
  const [record, setRecord] = useState<RecordedNote | null>(null);
  const open = (item: ActivityItem) => {
    if (hasRecordedWorkNote(item)) setRecord(item);
    else onOpenRelated(item);
  };
  const dialog = <AppDialog open={record !== null} onClose={() => setRecord(null)} title={t("personal.cancellationRecord")} heightTier="document" actions={record === null || record.work_item_ids.length === 0 ? null : <Button variant="secondary" onClick={() => { setRecord(null); onOpenRelated(record); }}>{t("personal.openRelatedPlan")}</Button>}>
    {record === null ? null : <div className="subject-sections">
      {record.goal === null ? null : <p><strong>{record.goal}</strong></p>}
      <time dateTime={new Date(record.recorded_at * 1000).toISOString()}>{formatAbsoluteInstant(record.recorded_at)}</time>
      <p className="recorded-work-note" tabIndex={0}>{record.note}</p>
    </div>}
  </AppDialog>;
  return { open, dialog };
}
