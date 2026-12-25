import { useEffect, useState } from "react";
import type { QRCodeToDataURLOptions } from "qrcode";

/** Dark on light in either appearance, so a phone can read the code. */
export const CARD_QR_COLORS = { dark: "#26221d", light: "#ffffff" };

/** The QR image of a text, drawn only while there is one. Pass the same `options` object on every render. */
export function useQrImage(text: string, options: QRCodeToDataURLOptions): { image: string; failure: unknown } {
  const [drawn, setDrawn] = useState<{ image: string; failure: unknown }>({ image: "", failure: null });
  useEffect(() => {
    let current = true;
    setDrawn({ image: "", failure: null });
    if (text !== "") {
      void import("qrcode")
        .then(({ default: qrCode }) => qrCode.toDataURL(text, { errorCorrectionLevel: "M", margin: 1, ...options }))
        .then((image) => { if (current) setDrawn({ image, failure: null }); })
        .catch((failure: unknown) => { if (current) setDrawn({ image: "", failure }); });
    }
    return () => { current = false; };
  }, [options, text]);
  return drawn;
}
