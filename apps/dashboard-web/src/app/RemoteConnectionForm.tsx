import { useState, type FormEvent } from "react";
import { t } from "@/infra/i18n/t";
import { useClientConnectionState } from "./clientConnectionState";

/** The address of a Host a person adds, and the one attempt to connect to it. */
export function useRemoteConnectionForm() {
  const { addRemoteConnection } = useClientConnectionState();
  const [origin, setOrigin] = useState("");
  const [failure, setFailure] = useState<unknown>(null);
  const [connecting, setConnecting] = useState(false);

  function submit(event: FormEvent) {
    event.preventDefault();
    setFailure(null);
    setConnecting(true);
    void addRemoteConnection(origin)
      .then(() => setOrigin(""))
      .catch(setFailure)
      .finally(() => setConnecting(false));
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
