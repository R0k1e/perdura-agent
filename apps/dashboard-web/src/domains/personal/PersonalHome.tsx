import { useId } from "react";
import type { ContextTarget } from "@/app/contextTarget";
import { useWorkspaceShellStore } from "@/app/workspaceShellStore";
import { Button } from "@/primitives/Button";
import { Grid } from "@/primitives/StyleUtilities";
import { t } from "@/infra/i18n/t";
import { personalStarters } from "./personalStarters";

/** What Perdura does, said once above the first conversation's composer. */
export function FirstUseIntroduction() {
  return <div className="personal-first-use-guide">
    <h1>{t("app.headline")}</h1>
  </div>;
}

export function FirstUseExamples({ target }: { target: ContextTarget }) {
  const { openConversation } = useWorkspaceShellStore();
  const headingId = useId();
  return <Grid as="section" columns="implicit" gap="normal" className="chat-starters" aria-labelledby={headingId}>
    <h2 id={headingId}>{t("personal.firstUse.examplesHeading")}</h2>
    <ul>{personalStarters().map(({ prompt, icon }) => <li key={prompt}>
      <Button variant="row" onClick={() => openConversation(target, null, prompt)}>
        <span className="chat-starter-icon" aria-hidden="true">{icon}</span><span className="chat-starter-prompt">{prompt}</span>
      </Button>
    </li>)}</ul>
  </Grid>;
}
