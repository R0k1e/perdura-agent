import { Fragment, useEffect, useId, useRef, useState, type ComponentProps, type FormEventHandler, type ReactNode } from "react";
import { ArrowRight } from "@phosphor-icons/react";
import { DisclosureCaret } from "./DisclosureCaret";
import { Button } from "./Button";
import { Cluster, Grid, Inline, Row, Split, Stack, Text } from "@/primitives/StyleUtilities";
import { StatusDot, type StatusTone } from "./StatusDot";
import { LoadingIndicator } from "./LoadingIndicator";
import { whenTruncated } from "./tooltip";
import { formatAbsoluteInstant } from "./timeFormat";

export type PageHeadStatus = Readonly<{ tone: StatusTone; word: string; reason?: ReactNode }>;

export function PageHeader({ title, status, metadata, actions, children, statusInMetadata = false }: {
  title: ReactNode;
  status?: PageHeadStatus;
  statusInMetadata?: boolean;
  metadata?: readonly ReactNode[];
  actions?: ReactNode;
  children?: ReactNode;
}) {
  const statusLine = status === undefined ? null : <Cluster as={statusInMetadata ? "span" : "p"} wrap="nowrap" align="baseline" gap="normal" className="page-head-status" data-tone={status.tone}>
    <StatusDot tone={status.tone} /><strong>{status.word}</strong>
    {status.reason === undefined ? null : <><span className="page-head-dash" aria-hidden="true">—</span><span className="page-head-reason" {...whenTruncated()}>{status.reason}</span></>}
  </Cluster>;
  return <Grid as="header" columns="implicit" gap="tight" className="page-head">
    {title == null && actions == null ? null : <Row align="center" gap="loose" className="page-head-title">{typeof title === "string" ? <h2 {...whenTruncated()}>{title}</h2> : title}{actions}</Row>}
    {statusInMetadata ? null : statusLine}
    {(metadata?.length ?? 0) === 0 && (!statusInMetadata || statusLine === null) ? null : <Text as="p" role="metadata" className="page-head-meta">
      {statusInMetadata ? statusLine : null}{metadata?.map((entry, index) => <span key={index}>{entry}</span>)}
    </Text>}
    {children}
  </Grid>;
}

export function FilterToolbar({ label, search, children, className, spacing = "compact" }: {
  label: string; search?: ReactNode; children: ReactNode; className?: string; spacing?: "compact" | "roomy" | "inset";
}) {
  return <Cluster as="section" className={className === undefined ? "layout-filter-toolbar" : `layout-filter-toolbar ${className}`} data-spacing={spacing} aria-label={label}>{search}{children}</Cluster>;
}

export function SectionHeading({ title, metadata, actions, className, headingId, level = 2 }: {
  title: ReactNode; metadata?: ReactNode; actions?: ReactNode; className?: string; headingId?: string; level?: 2 | 3;
}) {
  const Heading = level === 3 ? "h3" : "h2";
  return <Split as="header" gap="loose" className={className === undefined ? "product-section-heading" : `product-section-heading ${className}`}>
    <div className="product-section-title"><Heading id={headingId}>{title}</Heading></div>
    {metadata == null ? null : <Text as="div" role="metadata" className="product-section-metadata">{metadata}</Text>}
    {actions}
  </Split>;
}

export function RowList({ children, layout = "briefing" }: { children: ReactNode; layout?: "briefing" | "divided" }) {
  return <Grid as="ol" columns="implicit" className={layout === "divided" ? "subject-rows" : "briefing-rows"}>{children}</Grid>;
}

export function DetailActionRow({ title, detail, meta, onOpen }: {
  title: ReactNode;
  detail: ReactNode;
  meta: ReactNode;
  onOpen: () => void;
}) {
  return <li><Button variant="row" className="subject-row-action" onClick={onOpen}>
    <Grid as="span" columns="single" gap="tight" className="subject-row-copy"><strong>{title}</strong>{detail}</Grid>
    <Text role="metadata" className="subject-row-meta">{meta}</Text>
  </Button></li>;
}

/**
 * The one row shape of the briefing: a marker cell, a title line with an
 * optional badge, the time, and one detail line. Every date section uses it.
 */
export function ListRow({ mark, title, badge, detail, detailLines, at, unread, tone, label, className, onOpen }: {
  mark?: ReactNode;
  title: ReactNode;
  badge?: ReactNode;
  detail?: ReactNode;
  detailLines?: 1 | 2;
  at: number;
  unread?: boolean;
  tone?: "danger" | "done" | "neutral";
  label?: string;
  className?: string;
  onOpen: () => void;
}) {
  return <li>
    <Button variant="row" className={className === undefined ? "briefing-row" : `briefing-row ${className}`} data-unread={unread} data-tone={tone} aria-label={label} onClick={event => { event.currentTarget.focus({ preventScroll: true }); onOpen(); }}>
      <Grid as="span" columns="implicit" className="briefing-row-mark">{mark}</Grid>
      <Row as="span" align="center" gap="tight-normal" wrap="wrap" className="briefing-row-title"><strong>{title}</strong>{badge === undefined ? null : <Text role="metadata" weight="regular" className="briefing-row-badge">{badge}</Text>}</Row>
      <time className="briefing-row-time" dateTime={new Date(at * 1000).toISOString()}>{formatAbsoluteInstant(at)}</time>
      {detail === undefined || detail === null || detail === "" ? null : <span className="briefing-row-detail" data-lines={detailLines}>{detail}</span>}
    </Button>
  </li>;
}

export function ResultListRow({ title, version, summary, resources, source, meta, onOpen }: {
  title: string; version?: ReactNode; summary?: ReactNode; resources?: ReactNode;
  source?: ReactNode; meta: ReactNode; onOpen: () => void;
}) {
  return <Row as="article" align="center" gap="loose" className="personal-submission-row"><Grid columns="implicit" gap="tight" className="personal-submission-content">
    <Button variant="row" className="personal-submission-title" onClick={event => { event.currentTarget.focus(); onOpen(); }}>
      <strong>{title}</strong>{version == null ? null : <Text role="metadata" weight="regular">{version}</Text>}
    </Button>
    {summary}
    {resources == null ? null : <Text as="ul" role="metadata" className="personal-submission-resources">{resources}</Text>}
    {source == null ? null : <Text role="metadata" truncate className="personal-submission-source">{source}</Text>}
    <Text role="metadata" className="personal-submission-when">{meta}</Text>
  </Grid></Row>;
}

export function LayoutCard({ title, description, status, recordId, preview, statistics, activity, actions, openLabel, onOpen }: {
  title: string; description?: ReactNode; status?: ReactNode; recordId?: string;
  preview?: ReactNode; statistics?: ReactNode; activity?: ReactNode;
  actions?: ReactNode; openLabel: string; onOpen: () => void;
}) {
  return <Stack as="article" gap="0" className="personal-work-card" data-context-id={recordId}>
    <Row gap="loose" className="personal-work-card-title"><h2 {...whenTruncated()}>{title}</h2>{status == null ? null : <Text role="prose" tone="tertiary">{status}</Text>}</Row>
    {description == null ? null : <div className="personal-work-card-goal-wrap"><p className="personal-work-card-goal" {...whenTruncated()}>{description}</p></div>}
    <div className="personal-work-card-summary">{preview}</div>
    <div className="personal-work-card-observations">{statistics}</div>
    <footer>{activity}<Cluster className="personal-work-card-actions">{actions}</Cluster><Button variant="link" size="sm" aria-label={`${openLabel} ${title}`} onClick={onOpen}>{openLabel}<ArrowRight aria-hidden="true" size={15} /></Button></footer>
  </Stack>;
}

export function RequestList({ children }: { children: ReactNode }) {
  return <Grid columns="implicit" gap="normal" className="open-request-list"><ol>{children}</ol></Grid>;
}

type RequestCardState =
  | { expanded: boolean; children?: ReactNode; onOpen: () => void }
  | { answered: ReactNode };

export function RequestCard({ title, meta, marker, ...state }: {
  title: string; meta: ReactNode; marker: ReactNode;
} & RequestCardState) {
  const answered = "answered" in state;
  const content = <>{marker}<Grid as="span" columns="implicit" gap="tight" className="open-request-title">
    {answered ? <span className="open-request-answered">{state.answered}</span> : null}
    {title}
  </Grid><Text role="metadata" weight="regular" className="open-request-meta">{meta}</Text></>;
  if (answered) return <li className="open-request-row" data-state="answered" role="status"><div className="open-request-head">{content}</div></li>;
  return <li className="open-request-row" data-state={state.expanded ? "open" : "closed"}>
    <Button variant="row" className="open-request-head perdura-disclosure-control" aria-expanded={state.expanded} onClick={state.onOpen}>{content}<DisclosureCaret chevron open={state.expanded} /></Button>
    {state.expanded ? <div className="open-request-body">{state.children}</div> : null}
  </li>;
}

export function StatStrip({ children }: { children: ReactNode }) {
  return <div className="layout-stat-strip">{children}</div>;
}

export function FeedList({ children, showOwners = false }: { children: ReactNode; showOwners?: boolean }) {
  return <Grid as="ol" columns="single" gap="0" className="records-feed" data-owners={showOwners ? "shown" : undefined}>{children}</Grid>;
}

type FeedRowProps = Pick<ComponentProps<typeof Button>, "aria-expanded" | "aria-controls" | "aria-haspopup" | "onClick"> & {
  time: ReactNode;
  owner?: ReactNode;
  children: ReactNode;
  ending?: ReactNode;
  endingClassName?: string;
  endingTone?: StatusTone | "error";
  className?: string;
  "data-kind"?: string;
};

export function FeedRow({ time, owner, children, ending, endingClassName, endingTone, className, ...button }: FeedRowProps) {
  return <Grid as={Button} variant="row" columns="implicit" align="baseline" gap="normal" className={className === undefined ? "records-row" : `records-row ${className}`} {...button}>
    {time}{owner === undefined ? null : <Text role="metadata" truncate className="records-owner">{owner}</Text>}
    <Text tone="loud" truncate className="records-row-text">{children}</Text>
    <Inline as="span" align="center" gap="normal" className={`perdura-text-metadata ${endingClassName === undefined ? "records-row-end" : `records-row-end ${endingClassName}`}`} data-tone={endingTone}>{ending}</Inline>
  </Grid>;
}

export function FeedItem({ onOpen, ...row }: Omit<FeedRowProps, "onClick"> & { onOpen: () => void }) {
  return <li><FeedRow {...row} onClick={onOpen} /></li>;
}

export function LoadingState({ title, label }: { title: string; label: string }) {
  return <Stack as="section" gap="0" className="personal-work-loading" aria-label={title} aria-busy="true">
    <h2>{title}</h2><Cluster wrap="nowrap" justify="center" gap="normal" className="perdura-text-tertiary perdura-text-prose personal-work-loading-state"><LoadingIndicator label={label} /><p>{label}</p></Cluster>
  </Stack>;
}

export function ErrorState({ statement, context, action, evidence }: {
  statement: string; context?: ReactNode; action?: ReactNode; evidence?: ReactNode;
}) {
  return <Grid columns="implicit" gap="tight" className="failure-note failure-note--scoped" role="alert">
    <p className="failure-note__statement">{statement}</p>
    {context == null ? null : <p className="failure-note__context">{context}</p>}
    {action == null ? null : <div className="failure-note__action">{action}</div>}
    {evidence}
  </Grid>;
}

export function LayoutBadge({ children, tone = "neutral" }: { children: ReactNode; tone?: "neutral" | "waiting" | "solid" }) {
  const className = { neutral: "chip chip--soft", waiting: "chip is-wait", solid: "badge badge--solid" }[tone];
  return <span className={className}>{children}</span>;
}

export function ComposerControls({ children, className, onSubmit }: {
  children: ReactNode;
  className: string;
  onSubmit?: FormEventHandler<HTMLFormElement>;
}) {
  const classes = `layout-composer-controls ${className}`;
  return onSubmit === undefined
    ? <div className={classes}>{children}</div>
    : <form className={classes} onSubmit={onSubmit}>{children}</form>;
}

export function AttachmentName({ name, className, revealTruncated = false }: {
  name: string;
  className: string;
  revealTruncated?: boolean;
}) {
  return <Text truncate className={`layout-attachment-name ${className}`} {...(revealTruncated ? whenTruncated() : {})}>{name}</Text>;
}

type PageTab<T extends string> = { id: T; label: string; unreadLabel?: string };

export function PageTabs<T extends string>({ label, tabs, secondaryTabs = [], current, onChange }: {
  label: string;
  tabs: readonly PageTab<T>[];
  secondaryTabs?: readonly PageTab<T>[];
  current: string; onChange: (id: T) => void;
}) {
  const id = useId();
  const navigation = useRef<HTMLElement>(null);
  const [overflow, setOverflow] = useState({ start: false, end: false });
  useEffect(() => {
    const row = navigation.current;
    if (row === null || typeof ResizeObserver === "undefined") return;
    const update = () => setOverflow({ start: row.scrollLeft > 1, end: row.scrollWidth - row.clientWidth - row.scrollLeft > 1 });
    const observer = new ResizeObserver(update);
    observer.observe(row);
    for (const group of row.children) observer.observe(group);
    row.addEventListener("scroll", update);
    update();
    return () => { observer.disconnect(); row.removeEventListener("scroll", update); };
  }, []);
  const renderTabs = (entries: readonly PageTab<T>[], variant: "tab" | "ghost") => entries.map(tab => (
    <Fragment key={tab.id}>
      <Button variant={variant} size={variant === "ghost" ? "sm" : undefined} aria-current={current === tab.id ? "page" : undefined}
        aria-describedby={tab.unreadLabel === undefined ? undefined : `${id}-${tab.id}`}
        onClick={() => onChange(tab.id)}>
        {tab.label}{tab.unreadLabel === undefined ? null : <i className="unread-dot" aria-hidden="true" />}
      </Button>
      {tab.unreadLabel === undefined ? null : <span className="sr-only" id={`${id}-${tab.id}`}>{tab.unreadLabel}</span>}
    </Fragment>
  ));
  return <div className="personal-work-navigation-container" data-overflow-start={overflow.start} data-overflow-end={overflow.end}>
    <Row as="nav" align="center" ref={navigation} className="personal-work-navigation" aria-label={label}>
      <Row align="center" className="personal-work-primary-tabs">{renderTabs(tabs, "tab")}</Row>
      {secondaryTabs.length === 0 ? null : <Row align="center" className="personal-work-secondary-tabs">{renderTabs(secondaryTabs, "ghost")}</Row>}
    </Row>
  </div>;
}
