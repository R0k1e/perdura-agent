import { LinkSimple } from "@phosphor-icons/react";
import { t } from "@/infra/i18n";
import type { HookPhaseOutput } from "@/generated/ui/schemas";
import {
  CapabilityFact,
  SurfaceSection,
  SurfaceUnavailable,
} from "./CapabilityShapes";
import type { PluginSurfaceSectionProps } from "./pluginCapabilityModel";

// A raw enum member is not user copy; the phase reads as the sentence it means.
const HOOK_PHASE_LABEL_KEYS: Readonly<
  Record<
    HookPhaseOutput,
    "plugins.detail.hookPhasePreUse" | "plugins.detail.hookPhasePostUse"
  >
> = {
  "tool.pre_use": "plugins.detail.hookPhasePreUse",
  "tool.post_use": "plugins.detail.hookPhasePostUse",
};

export function HookSurfaceSection({ detail }: PluginSurfaceSectionProps) {
  const hooks = detail.hooks;
  return (
    <SurfaceSection
      count={hooks.length === 0 ? null : hooks.length}
      icon={<LinkSimple aria-hidden="true" size={16} />}
      surface="hook"
    >
      {hooks.length === 0 ? <SurfaceUnavailable surface="hook" /> : null}
      {hooks.map((hook) => (
        <CapabilityFact
          key={`${hook.phase}:${hook.hook_name}`}
          name={<code>{hook.hook_name}</code>}
          value={t(HOOK_PHASE_LABEL_KEYS[hook.phase], {
            tools: hook.tool_names.join(", "),
          })}
        />
      ))}
    </SurfaceSection>
  );
}
