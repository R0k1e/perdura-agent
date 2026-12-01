import { Row } from "@/primitives/StyleUtilities";
import { useId, type PropsWithChildren, type ReactNode } from "react";
import { Button } from "@/primitives/Button";
import { tooltip } from "@/primitives/tooltip";
function joinClassNames(...classes: Array<string | undefined>) { return classes.filter((name): name is string => name !== undefined && name !== "").join(" "); }
export type SidebarRowProps = { active?: boolean; label: ReactNode; marker?: ReactNode; onActivate?: () => void; rowTitle?: string; description?: string };
export function SidebarRow({ active = false, label, marker, onActivate, rowTitle, description }: SidebarRowProps) {
  const describedBy = useId();
  return <Row align="stretch" className={joinClassNames("sidebar-row-shell", active ? "is-active" : undefined)}><Button {...(rowTitle === undefined ? {} : tooltip(rowTitle))} aria-current={active ? "true" : undefined} className="sidebar-row" onClick={onActivate} variant="row" {...(description === undefined ? {} : { "aria-describedby": describedBy })}><span className="sidebar-row-marker">{marker}</span><span className="sidebar-row-label">{label}</span></Button>{description === undefined ? null : <span id={describedBy} className="sr-only">{description}</span>}</Row>;
}

export function SidebarGroupLabel({ children, secondaryAction }: PropsWithChildren<{ secondaryAction?: ReactNode }>) {
  const label = typeof children === "string" ? tooltip(children) : {};
  return <Row align="center" gap="normal" className="sidebar-group-label"><span className="sidebar-group-label-text" {...label}>{children}</span>{secondaryAction}</Row>;
}
