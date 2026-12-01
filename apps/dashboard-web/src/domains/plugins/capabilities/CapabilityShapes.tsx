import { Cluster, Grid, Inline, Row, Text } from "@/primitives/StyleUtilities";
import type { ReactNode } from "react";
import { DisclosurePanel } from "@/primitives/DisclosurePanel";
import { t } from "@/infra/i18n";
import {
  pluginSurfaceNameKey,
  pluginSurfaceUnavailableKey,
} from "@/infra/i18n/domains/plugins";
import type { PluginSurface } from "@/generated/ui/schemas";
import { PLUGIN_CONFIGURATION_SECTION_ID } from "./configurationRegion";
import { isConfigurationSurface } from "./pluginCapabilityModel";
import { hint } from "@/primitives/tooltip";

// Every section in the Capabilities region renders through this module and
// nothing else. There is one section head, two row shapes, one subsection
// label, one unavailable state, and one navigation link; a section that wanted a
// third shape would have to add it here, where the whole region would see it.

/**
 * The DOM id one declared surface answers to, so the header can link to it.
 * A configuration surface has no section of its own: it resolves to the region
 * that already renders it, which is where a reader following the link wanted to
 * end up anyway.
 */
export function pluginSurfaceSectionId(surface: PluginSurface): string {
  return isConfigurationSurface(surface)
    ? PLUGIN_CONFIGURATION_SECTION_ID
    : `plugin-surface-${surface}`;
}

export const PLUGIN_PACKAGE_REQUIREMENT_SECTION_ID = "plugin-package-requirements";

/**
 * One section: a head of exactly two children (title, count) and a body. A
 * section is a surface; nothing sits between it and the region.
 *
 * The head has no slot for prose. What the region is, its heading already says;
 * the only sentences left on the page are facts about this package.
 */
export function CapabilitySection({
  children,
  count,
  icon,
  id,
  title,
}: {
  children: ReactNode;
  count: ReactNode;
  icon: ReactNode;
  id: string;
  title: string;
}) {
  return (
    <section className="plugin-capability-section" id={id}>
      <Grid as="header" columns="implicit" gap="loose" className="plugin-capability-section-head">
        <Row as="h4" align="center" gap="normal" className="plugin-capability-section-title">
          {icon}
          {title}
        </Row>
        <Text role="metadata" className="plugin-capability-count">{count}</Text>
      </Grid>
      <div className="plugin-capability-section-body">{children}</div>
    </section>
  );
}

/** One surface section, titled from the i18n catalog by its member. */
export function SurfaceSection({
  children,
  count,
  icon,
  surface,
}: {
  children: ReactNode;
  count: ReactNode;
  icon: ReactNode;
  surface: PluginSurface;
}) {
  return (
    <CapabilitySection
      count={count}
      icon={icon}
      id={pluginSurfaceSectionId(surface)}
      title={t(pluginSurfaceNameKey(surface))}
    >
      {children}
    </CapabilitySection>
  );
}

/**
 * A labelled group inside one section, for the second thing a section reads
 * together with its own rows — Handles under Tools, Message definitions under
 * Message guides. It is a label, not a heading: the outline stops at h4.
 */
export function CapabilitySubsection({
  children,
  label,
}: {
  children: ReactNode;
  label: string;
}) {
  return (
    <Grid columns="single" gap="tight" className="plugin-capability-subsection">
      <span className="kicker">{label}</span>
      {children}
    </Grid>
  );
}

/**
 * Why a declared surface shows nothing. Omitting the section instead would read
 * as "this package has none", which is a different and false statement.
 */
export function CapabilityUnavailable({ reason }: { reason: string }) {
  return <Text as="p" role="supporting" className="plugin-capability-unavailable">{reason}</Text>;
}

/** The unavailable sentence written for one surface. */
export function SurfaceUnavailable({ surface }: { surface: PluginSurface }) {
  return <CapabilityUnavailable reason={t(pluginSurfaceUnavailableKey(surface))} />;
}

/**
 * Row shape A: name with caret, one-line description, optional trailing fact.
 *
 * The description is written once. A closed row clips it to its one line, so
 * the row stays an entry in a list rather than a paragraph, and opening the row
 * releases that same text to the room it needs — the body below carries the
 * callable contract and never the sentence again. A row with no body to open
 * cannot release it and carries it on `title`, the only place left for it.
 */
export function CapabilityRow({
  body,
  description,
  name,
  trailing,
}: {
  body?: ReactNode;
  description: string;
  name: string;
  trailing?: ReactNode;
}) {
  const summary = (
    <>
      <Cluster as="span" wrap="nowrap" align="baseline" gap="normal" className="plugin-capability-item-name">
        <code>{name}</code>
      </Cluster>
      <Text role="supporting" className="plugin-capability-item-description">{description}</Text>
      {trailing === undefined ? null : (
        <Inline as="span" align="baseline" gap="normal" className="plugin-capability-item-trailing">{trailing}</Inline>
      )}
    </>
  );
  if (body === undefined) {
    return (
      <li className="plugin-capability-item">
        <Grid align="baseline" columns="implicit" gap="loose"
          className="plugin-capability-item-summary plugin-capability-item-summary--static"
          {...hint(description)}
        >
          {summary}
        </Grid>
      </li>
    );
  }
  return (
    <li className="plugin-capability-item">
      <DisclosurePanel
        summary={summary}
        summaryClassName="plugin-capability-item-summary"
      >
        <Grid columns="single" gap="normal" className="plugin-capability-item-body-content">{body}</Grid>
      </DisclosurePanel>
    </li>
  );
}

/** The list every contract row lives in. */
export function CapabilityRowList({ children }: { children: ReactNode }) {
  return <Grid as="ul" columns="single" gap="0" className="plugin-capability-item-list">{children}</Grid>;
}

/** Row shape B: name and value over two tracks, no disclosure, reading size. */
export function CapabilityFact({ name, value }: { name: ReactNode; value: ReactNode }) {
  return (
    <Grid align="baseline" columns="implicit" className="plugin-capability-fact">
      <Text role="metadata" className="plugin-capability-fact-name">{name}</Text>
      <Grid as="span" columns="single" gap="tight" className="perdura-text-metadata plugin-capability-fact-value">{value}</Grid>
    </Grid>
  );
}

/** A note that qualifies the rows above it without becoming a row itself. */
export function CapabilityNote({ children }: { children: ReactNode }) {
  return <Cluster as="p" className="perdura-text-supporting plugin-capability-section-note">{children}</Cluster>;
}
