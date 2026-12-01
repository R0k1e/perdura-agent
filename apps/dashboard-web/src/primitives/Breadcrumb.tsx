import { Inline, Row } from "@/primitives/StyleUtilities";
import type { ReactNode } from "react";
import { Button } from "@/primitives/Button";

export type BreadcrumbSegment = Readonly<{
  current?: boolean;
  label: ReactNode;
  onSelect?: () => void;

}>;

export function Breadcrumb({
  ariaLabel,
  segments,
}: {
  ariaLabel: string;
  segments: readonly BreadcrumbSegment[];
}) {
  return (
    <Row as="nav" align="center" gap="tight" wrap="wrap" aria-label={ariaLabel} className="perdura-breadcrumb">
      {segments.map((segment, index) => (
        <Inline as="span" align="center" gap="tight" className="perdura-breadcrumb__entry" key={index}>
          {index === 0 ? null : (
            <span aria-hidden="true" className="perdura-breadcrumb__separator">
              ›
            </span>
          )}
          {segment.onSelect === undefined ? (
            <span
              aria-current={segment.current ? "page" : undefined}
              className="perdura-breadcrumb__segment"
            >
              <span className="perdura-breadcrumb__value">{segment.label}</span>
            </span>
          ) : (
            <Button
              aria-current={segment.current ? "page" : undefined}
              className="perdura-breadcrumb__segment perdura-breadcrumb__segment--link"
              onClick={segment.onSelect}
              type="button"
              variant="row"
            >
              <span className="perdura-breadcrumb__value">{segment.label}</span>
            </Button>
          )}
        </Inline>
      ))}
    </Row>
  );
}
