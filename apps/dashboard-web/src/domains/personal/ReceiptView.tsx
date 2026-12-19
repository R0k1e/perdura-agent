import { Fragment, useId, useState, type MouseEventHandler, type ReactNode } from "react";
import { CaretRight } from "@phosphor-icons/react";
import perduraMark from "@/assets/perdura-mark.svg?inline";
import { Button } from "@/primitives/Button";
import { Cluster } from "@/primitives/StyleUtilities";
import { t } from "@/infra/i18n/t";
import { ActivityParts } from "./activityLine";
import type { RecordRow } from "./jobRecord";
import { RECEIPT_RESULT_LIMIT, receiptRowParts, receiptRowTone, receiptTime, receiptTitle, type Delivered, type Receipt, type Total } from "./receiptModel";
import { PendingDecisionPager } from "./PendingDecisionPager";
import { ReceiptShare } from "./ReceiptShare";
import { WorkMetadataText } from "./WorkMetadataEditor";

function ReceiptRule() {
  return <div className="receipt-rule"><hr /></div>;
}

function RecordCaret() {
  return <><span className="sr-only"> {t("personal.receipt.openActivity")}</span><CaretRight className="receipt-row-caret" aria-hidden="true" size={14} /></>;
}

type WorkFigure = Total & { link?: { href: string; onClick: MouseEventHandler<HTMLAnchorElement> } };

function figureValue(total: WorkFigure): ReactNode {
  return total.secondValue === undefined ? total.value : <>{total.value}<br />{total.secondValue}</>;
}

export function WorkFigures({ totals, layout = "receipt" }: { totals: readonly WorkFigure[]; layout?: "receipt" | "summary" | "period" }) {
  const className = layout === "summary" ? "work-figures work-figures--summary" : layout === "period" ? "work-figures work-figures--period" : "work-figures";
  return <dl className={className}>{totals.map(total => <div key={total.key} className="work-figure" data-figure={total.key} data-linked={total.link !== undefined || undefined}>
    <dt>{total.label}</dt>
    <dd>{total.link === undefined ? figureValue(total) : <a {...total.link} className="work-figure-link" aria-label={[total.label, total.value, total.secondValue].filter(part => part !== undefined).join(" ")}>{figureValue(total)}</a>}
      {total.secondLine === undefined ? null : <span className="work-figure-note">{total.secondLine}</span>}
      {total.usage === undefined ? null : <span className="work-figure-usage">{total.usage.map((part, index) => <Fragment key={part}>{index === 0 ? null : "\u00a0· "}<span>{part}</span></Fragment>)}</span>}
    </dd>
  </div>)}</dl>;
}

/** The receipt on paper. Each record line opens its position in Activity. */
export function ReceiptView({ receipt, close, onOpenRow, onOpenResult, activityLink, decision }: { receipt: Receipt; close?: ReactNode; onOpenRow: (row: RecordRow) => void; onOpenResult: (result: Delivered) => void; activityLink: ReactNode; decision: (request: Receipt["pending"][number]) => ReactNode }) {
  const [recordExpanded, setRecordExpanded] = useState(false);
  const [resultsExpanded, setResultsExpanded] = useState(false);
  const recordId = useId();
  const resultsId = useId();
  const header = receiptTitle(receipt);
  const record = recordExpanded ? receipt.fullRecord : receipt.record;
  const results = resultsExpanded ? receipt.delivered : receipt.delivered.slice(-RECEIPT_RESULT_LIMIT);
  const canExpandRecord = receipt.fullRecord.length !== receipt.record.length || receipt.fullRecord.some((row, index) => row !== receipt.record[index]);
  return <div className="receipt-printer"><div className="receipt-slot" aria-hidden="true" /><div className="receipt-feed"><article className="receipt-paper" data-outcome={receipt.outcome.kind}>
    <header className="receipt-header">
      <div className="receipt-top">
        <Cluster as="span" align="center" gap="normal" wrap="nowrap"><img src={perduraMark} alt="" width={20} height={20} /><b>{header.brand}</b></Cluster>
        <span className="receipt-stamp" data-tone={header.tone}>{header.stamp}</span>
        <ReceiptShare receipt={receipt} />
        {close}
      </div>
      <h2 className="receipt-title">{header.title}</h2>
      <WorkFigures totals={receipt.totals} />
      {receipt.outcome.why === null ? null : <p className="receipt-why">{receipt.outcome.why}</p>}
    </header>
    <ReceiptRule />
    <section className="receipt-section">
      <h3 className="receipt-label">{t("personal.receipt.workItem")}</h3>
      <WorkMetadataText field="workItem" text={receipt.workItem} />
    </section>
    {receipt.fullRecord.length === 0 ? null : <>
      <ReceiptRule />
      <section className="receipt-section">
        <div className="receipt-section-head">
          <h3 className="receipt-label">{t("personal.receipt.record")}</h3>
          <div className="receipt-record-controls">
            {canExpandRecord ? <Button variant="link" size="sm" className="receipt-link" aria-controls={recordId} aria-expanded={recordExpanded} onClick={() => setRecordExpanded(value => !value)}>
              {t(recordExpanded ? "personal.receipt.hideRecord" : "personal.receipt.showRecord")}
            </Button> : null}
            {activityLink}
          </div>
        </div>
        <ol id={recordId} className="receipt-list">{record.map(row => <li key={row.key} data-record-kind={row.kind}>
          {row.kind === "hidden" || row.kind === "code_runs"
            ? <Button variant="row" className="receipt-note" onClick={() => onOpenRow(row)}><span className="receipt-note-text">{receiptRowParts(row, receipt).lead}</span><RecordCaret /></Button>
            : <Button variant="row" className="receipt-row" data-tone={receiptRowTone(row)} data-delivery={row.item.kind === "result_submission" || undefined} onClick={() => onOpenRow(row)}><time className="receipt-time" dateTime={new Date(row.at * 1000).toISOString()}>{receiptTime(row.at)}</time><ActivityParts parts={receiptRowParts(row, receipt, !recordExpanded)} /><RecordCaret /></Button>}
        </li>)}</ol>
        <PendingDecisionPager requests={receipt.pending}>{decision}</PendingDecisionPager>
      </section>
    </>}
    {results.length === 0 ? null : <>
      <ReceiptRule />
      <section className="receipt-section">
        <div className="receipt-section-head">
          <h3 className="receipt-label">{t("personal.receipt.delivered")}</h3>
          {receipt.delivered.length > RECEIPT_RESULT_LIMIT ? <Button variant="link" size="sm" className="receipt-link" aria-controls={resultsId} aria-expanded={resultsExpanded} onClick={() => setResultsExpanded(value => !value)}>
            {t(resultsExpanded ? "personal.receipt.hideResults" : "personal.receipt.showResults")}
          </Button> : null}
        </div>
        <ul id={resultsId} className="receipt-list">{results.map(item => <li key={item.key}>
          <Button variant="row" className="receipt-item" onClick={() => onOpenResult(item)}><strong>{item.title}</strong><span>{item.detail}</span></Button>
        </li>)}</ul>
      </section>
    </>}
  </article></div></div>;
}
