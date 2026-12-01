import perduraMark from "@/assets/perdura-mark.svg?inline";
import { Cluster } from "@/primitives/StyleUtilities";
import { t } from "@/infra/i18n/t";

/** The product name set in Young Serif, with the size set by its placement. */
export function ProductWordmark() {
  const name = t("shell.sidebarNav.brandName");
  return <span aria-label={name} className="product-wordmark" role="img">{name}</span>;
}

export function ProductBrand({ className }: { className?: string }) {
  return (
    <Cluster wrap="nowrap" gap="tight" className={className}>
      <img src={perduraMark} alt="" width={22} height={22} className="product-brand-mark" />
      <ProductWordmark />
    </Cluster>
  );
}
