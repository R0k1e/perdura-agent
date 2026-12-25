import { useState, type FormEvent } from "react";
import { t } from "@/infra/i18n/t";
import { useAction } from "@/primitives/useAction";
import { useClientConnectionState } from "./clientConnectionState";

/** The address of a Host a person adds, and the one attempt to connect to it. */
export function useRemoteConnectionForm() {
  const { addRemoteConnection } = useClientConnectionState();
  const [origin, setOrigin] = useState("");
  const { busy: connecting, failure, run } = useAction();

  function submit(event: FormEvent) {
    event.preventDefault();
    void run(() => addRemoteConnection(origin).then(() => setOrigin("")));
  }

  return { blocked: connecting || origin.trim().length === 0, connecting, failure, origin, setOrigin, submit };
}

export function RemoteOriginField({ form, id, label }: { form: ReturnType<typeof useRemoteConnectionForm>; id: string; label: string }) {
  return (
    <>
      <label htmlFor={id}>{label}</label>
      <input
        id={id}
        autoComplete="url"
        inputMode="url"
        placeholder={t("app.remoteBackendGuide.urlPlaceholder")}
        value={form.origin}
        onChange={(event) => form.setOrigin(event.target.value)}
      />
    </>
  );
}
