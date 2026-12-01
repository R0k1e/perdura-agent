import { Grid, Stack } from "@/primitives/StyleUtilities";
import type { ReactNode } from "react";
import { SectionHeading } from "@/primitives/DashboardLayout";

export function ProductPage({ children, className = "", fill = false }: { children: ReactNode; className?: string; fill?: boolean }) {
  return <Stack as="section" gap="0" className="product-page" data-layout={fill ? "fill" : "flow"}><div className={`product-page-canvas${className === "" ? "" : ` ${className}`}`}>{children}</div></Stack>;
}

export function ProductSection({ title, metadata, children }: { title: ReactNode; metadata?: ReactNode; children: ReactNode }) {
  return <Grid as="section" columns="implicit" gap="loose" className="product-section"><SectionHeading title={title} metadata={metadata} /><Grid columns="implicit" gap="loose" className="product-section-body">{children}</Grid></Grid>;
}

export { SectionHeading as ProductSectionHeading };

export function ProductSubsectionHeading({ title }: { title: ReactNode }) {
  return <h3 className="product-subsection-heading">{title}</h3>;
}
