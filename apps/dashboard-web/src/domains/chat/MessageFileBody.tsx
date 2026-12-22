import { useContext, useMemo } from "react";
import { useMutation, useQuery } from "@tanstack/react-query";
import type { DashboardFileLinkViewOutput, DashboardCodeRunRefOutput } from "@/generated/ui/schemas";
import { dashboardOpenLocalFile, dashboardResolveMessageLinks } from "@/generated/ui/client";
import { createMutationIntent, mutationRequestOptions } from "@/infra/platform/mutationIntent";
import { MarkdownBlock } from "@/primitives/MarkdownBlock";
import { RetryableFailure } from "@/domains/personal/ContextQueryView";
import { MessageReferenceContext, type MessageReferenceActions } from "./MessageReferenceCards";
import { relativizeMessageBody } from "@/primitives/hostPaths";
import { useInsideContextPaths } from "./useInsideContextPaths";
import { fileReference, messageFileDestinations } from "./messageReferences";
import { messageDashboardLink } from "./messageDashboardLinks";
import type { MarkdownLinkRoute } from "@/primitives/MarkdownBlock";

/** A Dashboard link opens in the Dashboard; a Host service path is only its words. */
function dashboardRoute(actions: MessageReferenceActions | null): (href: string) => MarkdownLinkRoute {
  return (href) => {
    const link = messageDashboardLink(href);
    if (link === null) return undefined;
    const open = actions?.openDashboardLink;
    if (link.kind === "inert" || open === undefined) return "text";
    return () => open(link);
  };
}

type Props = {
  body: string;
  origin: DashboardCodeRunRefOutput | null;
  onWorkspaceFile?: (origin: DashboardCodeRunRefOutput, path: string) => void;
};

export function MessageFileBody(props: Props) {
  const actions = useContext(MessageReferenceContext);
  if (actions?.api != null && props.origin !== null) return <ResolvedMessageBody {...props} actions={actions} origin={props.origin} />;
  return <MarkdownBlock authoring="message" text={props.body} routeLink={dashboardRoute(actions)}
    internalLinkEnabled={(href) => props.origin !== null && props.onWorkspaceFile !== undefined && fileReference(href) !== null}
    onInternalLink={(href) => {
      const reference = fileReference(href);
      if (reference !== null && props.origin !== null) props.onWorkspaceFile?.(props.origin, reference.path);
    }} />;
}

function ResolvedMessageBody({ body: written, origin, actions }: Props & { origin: DashboardCodeRunRefOutput; actions: MessageReferenceActions }) {
  // The stored text is the Agent's own; the reader sees a path inside this Context's files as the path within it.
  const places = useInsideContextPaths(actions.api, actions.connectionId, origin.context_id, [written]);
  const body = useMemo(() => relativizeMessageBody(written, places), [written, places]);
  const destinations = useMemo(() => messageFileDestinations(body), [body]);
  const links = useQuery({
    queryKey: ["message-file-links", actions.connectionId, origin.context_id, origin.inference_id, destinations],
    enabled: destinations.length > 0,
    queryFn: ({ signal }) => dashboardResolveMessageLinks(origin.context_id, { destinations: [...destinations] }, { inference_id: origin.inference_id }, { signal }, actions.api?.fetch),
  });
  const open = useMutation({ mutationFn: (path: string) => dashboardOpenLocalFile({ path }, mutationRequestOptions(createMutationIntent({ path })), actions.api?.fetch) });
  const target = (href: string): DashboardFileLinkViewOutput | undefined => links.data?.find((link) => link.destination === href.trim().split(/[#?]/u)[0]);
  const follow = (href: string) => {
    const link = target(href);
    if (link === undefined) return;
    if (link.root !== null) actions.openFile(origin, link.path, link.root);
    else if (actions.localFiles === true) open.mutate(link.path);
  };
  return <>
    <MarkdownBlock authoring="message" text={body} routeLink={dashboardRoute(actions)} onInternalLink={follow} internalLinkEnabled={(href) => {
      const link = target(href);
      return link !== undefined && (link.root !== null || actions.localFiles === true);
    }} />
    {links.isError ? <RetryableFailure connectionId={actions.connectionId} failure={links.error} onRetry={() => { void links.refetch(); }} /> : null}
    {open.isError ? <RetryableFailure connectionId={actions.connectionId} failure={open.error} onRetry={() => open.mutate(open.variables)} /> : null}
  </>;
}
