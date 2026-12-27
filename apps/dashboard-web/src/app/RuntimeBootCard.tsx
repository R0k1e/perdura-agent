import type { ReactNode } from "react";
import { WarningDiamond } from "@phosphor-icons/react";
import { Grid, Row, Text } from "@/primitives/StyleUtilities";
import { LoadingIndicator } from "@/primitives/LoadingIndicator";

/** The one card a person sees while no Dashboard can open. */
export function BootCard({ children }: { children: ReactNode }) {
  return (
    <Grid columns="implicit" className="runtime-boot-screen">
      <Grid as="article" columns="implicit" gap="tight" className="pane-frame pane-body runtime-boot-card">{children}</Grid>
    </Grid>
  );
}

export function BootAlert({ icon = <WarningDiamond size={18} weight="bold" />, title }: { icon?: ReactNode; title: string }) {
  return (
    <Row align="center" gap="normal" className="runtime-boot-alert">
      {icon}
      <strong>{title}</strong>
    </Row>
  );
}

export function BootProgress({ apiRootUrl, body, kicker, progress = null, title }: { apiRootUrl: string; body: string; kicker: string; progress?: string | null; title: string }) {
  return (
    <BootCard>
      <LoadingIndicator label={title} size="lg" />
      <span className="kicker">{kicker}</span>
      <h1>{title}</h1>
      <p>{body}</p>
      {progress === null ? null : <Text as="p" role="metadata">{progress}</Text>}
      <code>{apiRootUrl}</code>
    </BootCard>
  );
}
