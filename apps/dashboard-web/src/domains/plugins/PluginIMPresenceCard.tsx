import { Cluster, Grid, Text } from "@/primitives/StyleUtilities";
import { ArrowSquareOut } from "@phosphor-icons/react";
import { useEffect, useState } from "react";
import type { DashboardIMPresenceViewOutput } from "@/generated/ui/schemas";
import { t } from "@/infra/i18n";
import { formatAbsoluteInstant } from "@/primitives/timeFormat";

/**
 * One live IM connection as a person needs it: which bot to write to, and
 * whether the connection hears them. While the connection still waits for a
 * first message, the bot's own chat link and its QR make the right bot the
 * one the person opens.
 */
export function PluginIMPresenceCard({ presence }: { presence: DashboardIMPresenceViewOutput }) {
  const [qrImage, setQrImage] = useState("");
  const openUrl = presence.awaiting_first_message ? presence.open_url : "";

  useEffect(() => {
    let cancelled = false;
    if (openUrl === "") {
      setQrImage("");
      return () => {
        cancelled = true;
      };
    }
    void import("qrcode")
      .then((module) => module.toDataURL(openUrl, {
        color: { dark: "#26221d", light: "#ffffff" },
        errorCorrectionLevel: "M",
        margin: 1,
        width: 180,
      }))
      .then((value) => {
        if (!cancelled) {
          setQrImage(value);
        }
      })
      .catch(() => {
        if (!cancelled) {
          setQrImage("");
        }
      });
    return () => {
      cancelled = true;
    };
  }, [openUrl]);

  const botName = presence.bot_name === "" ? presence.name : presence.bot_name;
  return (
    <Grid as="section" columns="single" gap="normal"
      aria-label={t("plugins.detail.imPresenceTitle")}
      className="plugin-im-presence"
      data-awaiting-first-message={presence.awaiting_first_message ? "true" : "false"}
    >
      <Cluster wrap="nowrap" gap="normal" className="plugin-im-presence-identity">
        {presence.bot_avatar_url === "" ? null : (
          <img alt="" className="plugin-im-presence-avatar" src={presence.bot_avatar_url} />
        )}
        <div>
          <strong>{botName}</strong>
          {presence.app_id === "" ? null : (
            <Text as="p" role="supporting" className="plugin-capability-note">
              {t("plugins.detail.imPresenceAppId")} <code>{presence.app_id}</code>
            </Text>
          )}
        </div>
      </Cluster>
      {openUrl === "" ? null : (
        <Grid columns="single" gap="tight" className="plugin-im-presence-open">
          <p>{t("plugins.detail.imPresenceAwaiting")}</p>
          <a className="btn btn--secondary btn--sm" href={openUrl} rel="noreferrer" target="_blank">
            <ArrowSquareOut aria-hidden="true" size={16} />
            {t("plugins.detail.imPresenceOpen")}
          </a>
          {qrImage === "" ? null : (
            <img alt={t("plugins.detail.imPresenceQrAlt", { name: botName })} src={qrImage} />
          )}
        </Grid>
      )}
      <Grid as="dl" columns="implicit" gap="tight" className="plugin-im-presence-activity">
        <div>
          <dt>{t("plugins.detail.imPresenceLastReceived")}</dt>
          <dd>
            {presence.last_received_at === null
              ? t("plugins.detail.imPresenceNothingReceived")
              : formatAbsoluteInstant(presence.last_received_at)}
          </dd>
        </div>
        <div>
          <dt>{t("plugins.detail.imPresenceLastDrop")}</dt>
          <dd>
            {presence.last_drop_reason === "" ? t("plugins.detail.none") : (
              <>
                <code>{presence.last_drop_reason}</code>
                {presence.last_dropped_at === null ? null : (
                  <> · {formatAbsoluteInstant(presence.last_dropped_at)}</>
                )}
              </>
            )}
          </dd>
        </div>
      </Grid>
    </Grid>
  );
}
