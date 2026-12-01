import { Brain } from "@phosphor-icons/react";
import {
  CapabilityFact,
  SurfaceSection,
  SurfaceUnavailable,
} from "./CapabilityShapes";
import type { PluginSurfaceSectionProps } from "./pluginCapabilityModel";

export function MemorySurfaceSection({ detail }: PluginSurfaceSectionProps) {
  const memory = detail.memory;
  const declared = memory !== null && memory !== undefined;
  return (
    <SurfaceSection
      count={declared ? 1 : null}
      icon={<Brain aria-hidden="true" size={16} />}
      surface="memory"
    >
      {declared ? null : <SurfaceUnavailable surface="memory" />}
      {declared ? (
        <CapabilityFact
          name={<code>{memory.provider_name}</code>}
          value={memory.injection_rule}
        />
      ) : null}
    </SurfaceSection>
  );
}
