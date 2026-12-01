import type {
  OwnerScopeKind,
  PluginBindingLoadStateOutput,
  PluginBindingViewOutput,
  PluginBindingsViewOutput,
  DashboardPluginCatalogFamilyViewOutput,
  DashboardPluginCatalogVersionViewOutput,
  PluginConfigStateOutput,
  PluginFamilyRemovalResultViewOutput,
  PluginRemovalResultViewOutput,
} from "@/generated/ui/schemas";
import { t } from "@/infra/i18n";
import {
  pluginConfigStateLabelKey,
  pluginLoadStateLabelKey,
  pluginScopeLabelKey,
} from "@/infra/i18n/domains/plugins";

export function resolvePluginBinding(bindings: PluginBindingsViewOutput, name: string): PluginBindingViewOutput | null {
  return bindings.instance.find((binding) => binding.name === name) ?? null;
}

export function reconcilePluginSelection(
  visibleFamilies: readonly DashboardPluginCatalogFamilyViewOutput[],
  selectedName: string | null,
): string | null {
  if (
    selectedName !== null &&
    visibleFamilies.some((family) => family.name === selectedName)
  ) {
    return selectedName;
  }
  return visibleFamilies[0]?.name ?? null;
}

export function resolveExactVersion(
  family: DashboardPluginCatalogFamilyViewOutput,
  version: string,
): DashboardPluginCatalogVersionViewOutput | null {
  return family.versions.find((candidate) => candidate.version === version) ?? null;
}

type PluginRemovalRefusal = NonNullable<PluginRemovalResultViewOutput["refusal"]>;

type PluginRemovalOwnerReference = Readonly<{ scope: OwnerScopeKind; context_id?: string | null }>;

function describeOwnerReference(reference: PluginRemovalOwnerReference): string {
  return reference.scope === "instance" ? t("plugins.removal.ownerInstance") : t("plugins.removal.ownerContext", { contextId: reference.context_id ?? "" });
}

/**
 * The refusal reason as one sentence a user can act on. The backend supplies the
 * kind and its owner references; every word rendered here comes from the catalog.
 */
export function describePluginRemovalRefusal(
  refusal: PluginRemovalRefusal,
): string {
  if (refusal.kind === "absent") {
    return t("plugins.removal.refusedAbsent");
  }
  if (refusal.kind === "builtin") {
    return t("plugins.removal.refusedBuiltin");
  }
  if (refusal.kind === "bound") {
    return t("plugins.removal.refusedBound", {
      owners: refusal.references.map(describeOwnerReference).join(", "),
    });
  }
  if (refusal.kind === "skill_pinned") {
    return t("plugins.removal.refusedSkillPinned", {
      references: refusal.references
        .map((reference) =>
          t("plugins.removal.contextSkillReference", {
            skill: reference.skill_name,
            contextId: reference.owner.context_id ?? "",
          }),
        )
        .join(", "),
    });
  }
  return t("plugins.removal.refusedDependency", {
    dependents: refusal.dependents
      .map((dependent) =>
        t("plugins.removal.pluginReference", {
          name: dependent.name,
          version: dependent.version,
        }),
      )
      .join(", "),
  });
}

type PluginFamilyRemovalRefusal = NonNullable<
  PluginFamilyRemovalResultViewOutput["refusal"]
>;

/**
 * The whole-package delete refusal as one sentence. A blocked refusal reuses the
 * single-version reason for each blocked version, so the message the user reads is
 * the same one a per-version remove would report, prefixed by the version.
 */
export function describePluginFamilyRemovalRefusal(
  refusal: PluginFamilyRemovalRefusal,
): string {
  if (refusal.kind === "absent") {
    return t("plugins.removal.familyAbsent");
  }
  return t("plugins.removal.familyBlocked", {
    items: refusal.blocked
      .map((entry) =>
        t("plugins.removal.familyBlockedItem", {
          version: entry.version,
          reason: describePluginRemovalRefusal(entry.refusal),
        }),
      )
      .join("; "),
  });
}

export function pluginScopeLabel(scope: OwnerScopeKind): string {
  return t(pluginScopeLabelKey(scope));
}

function pluginLoadStateLabel(state: PluginBindingLoadStateOutput): string {
  return t(pluginLoadStateLabelKey(state));
}

/** What a configuration state says, or null when it says nothing worth a clause. */
function pluginConfigStateLabel(state: PluginConfigStateOutput): string | null {
  const key = state === "required" ? pluginConfigStateLabelKey(state) : null;
  if (key === null) {
    return null;
  }
  return t(key);
}

/** The runtime health of a binding as one readable phrase, never bare enum members. */
export function pluginRuntimeStateLabel(binding: PluginBindingViewOutput): string {
  const load = binding.load_state === "failed" ? pluginLoadStateLabel(binding.load_state) : t("plugins.detail.stateEnabled");
  const config = pluginConfigStateLabel(binding.config_state);
  const cause = binding.load_diagnostic?.agent_sentence || binding.load_diagnostic?.developer.summary;
  if (binding.load_state === "failed" && cause) return `${load}: ${cause}`;
  if (config === null) {
    return load;
  }
  return t("plugins.detail.runtimeState", { load, config });
}
