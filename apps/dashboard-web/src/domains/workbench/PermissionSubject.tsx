import { Text } from "@/primitives/StyleUtilities";

import type { PermissionRequirementOutput } from "@/generated/ui/schemas";
import { permissionLevelLabel, permissionObjectKindLabel, permissionObjectName } from "@/infra/i18n/permissionObjectLabels";

/** The same canonical object and level is read on rules and approval cards. */
export function PermissionSubject({ subject }: { subject: PermissionRequirementOutput }) {
  return <span className="access-subject-object">
    <span className="chip chip--soft access-badge">{permissionObjectKindLabel(subject.object)}</span>{" "}
    <strong>{permissionLevelLabel(subject.level)}</strong>{" "}
    <Text as="code" role="metadata" className="access-path">{permissionObjectName(subject.object)}</Text>
  </span>;
}
