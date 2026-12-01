import { useWorkspaceNavigation } from "@/app/useWorkspaceNavigation";
import { PersonalHomeRoute } from "./PersonalProgressRoutes";

export function HomeRouteView() {
  const { openContext } = useWorkspaceNavigation();
  return <PersonalHomeRoute onNavigate={openContext} />;
}
