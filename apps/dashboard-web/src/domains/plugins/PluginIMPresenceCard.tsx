import { Cluster, Grid, Text } from "@/primitives/StyleUtilities";
import { ArrowSquareOut } from "@phosphor-icons/react";
import type { DashboardIMPresenceViewOutput } from "@/generated/ui/schemas";
import { t } from "@/infra/i18n";
import { formatAbsoluteInstant } from "@/primitives/timeFormat";
import { CARD_QR_COLORS, useQrImage } from "@/primitives/useQrImage";

const PRESENCE_QR = { color: CARD_QR_COLORS, width: 180 };

/**
 * One IM connection as a person needs it: which bot to write to, and
 * whether the connection hears them or why it may not connect. While the
 * connection still waits for a first message, the bot's own chat link and its
 * QR make the right bot the one the person opens.
 */
export function PluginIMPresenceCard({ presence }: { presence: DashboardIMPresenceViewOutput }) {
  const openUrl = presence.awaiting_first_message ? presence.open_url : "";

  const { image: qrImage } = useQrImage(openUrl, PRESENCE_QR);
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
      {presence.refusal !== "" ? (
        <Grid columns="single" gap="tight">
          <p>{t("plugins.detail.imPresenceRefused")}</p>
          <p>{presence.refusal}</p>
        </Grid>
      ) : (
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
      )}
    </Grid>
  );
}
