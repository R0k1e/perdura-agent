import { Row } from "@/primitives/StyleUtilities";
import { Fragment, type ReactNode } from "react";
import { PushPin, PushPinSlash } from "@phosphor-icons/react";
import { PageTabs } from "@/primitives/DashboardLayout";
import { Button } from "@/primitives/Button";
import type { ContextPage } from "@/app/contextTarget";
import { ProductPage } from "@/shell/ProductPage";
import { t } from "@/infra/i18n/t";
import { whenTruncated } from "@/primitives/tooltip";

export type LocationCrumb = Readonly<{ label: string; onOpen: () => void }>;

/**
 * Where the reader is, as the path of what contains the page: the page's own
 * subject is its head, so the path never repeats it.
 */
export function LocationPath({ crumbs }: { crumbs: readonly LocationCrumb[] }) {
  return <Row as="h1" align="baseline" gap="normal" className="wa-text-truncate personal-location-title personal-location-path">{crumbs.map((crumb, index) => <Fragment key={index}>{index === 0 ? null : <span className="personal-location-separator" aria-hidden="true">/</span>}<Button className="personal-location-crumb" variant="row" {...whenTruncated()} onClick={crumb.onOpen}>{crumb.label}</Button></Fragment>)}</Row>;
}

const PRIMARY_WORK_TABS = ["progress", "applications", "triggers"] as const satisfies readonly ContextPage[];
const SECONDARY_WORK_TABS = ["files", "settings"] as const satisfies readonly ContextPage[];
export type WorkTab = (typeof PRIMARY_WORK_TABS)[number] | (typeof SECONDARY_WORK_TABS)[number];
export type WorkPageLabels = Readonly<Record<WorkTab, string>>;

export function WorkPinButton({ pinned, label, onToggle, role }: {
  role?: "menuitem";
  pinned: boolean;
  label: string;
  onToggle: () => void;
}) {
  return <Button role={role} variant="row" aria-label={label} aria-pressed={role === undefined ? pinned : undefined} onClick={onToggle}>{pinned ? <PushPinSlash size={16} aria-hidden="true" /> : <PushPin size={16} aria-hidden="true" />}{label}</Button>;
}

/** Workspace destinations keep progress, applications and files closest to hand; the conversation is the chat column. */
export function WorkPageLayout({ destination, head, labels, marks, navigationLabel, onNavigate, children }: {
  destination: ContextPage;
  /** The tabs that hold something the person has not yet opened. */
  marks?: Readonly<Partial<Record<WorkTab, boolean>>>;
  head?: ReactNode;
  labels: WorkPageLabels;
  navigationLabel: string;
  onNavigate: (destination: WorkTab) => void;
  children: ReactNode;
}) {
  const tabs = (items: readonly WorkTab[]) => items.map(id => ({
    id,
    label: labels[id],
    unreadLabel: marks?.[id] === true ? t("personal.hasNew") : undefined,
  }));
  // Every tab shares one column so switching tabs moves nothing.
  return <ProductPage className="personal-work-canvas personal-work-column" fill={destination === "files" || destination === "applications"}>
    {head}
    <PageTabs label={navigationLabel} tabs={tabs(PRIMARY_WORK_TABS)} secondaryTabs={tabs(SECONDARY_WORK_TABS)} current={destination} onChange={onNavigate} />
    {children}
  </ProductPage>;
}
