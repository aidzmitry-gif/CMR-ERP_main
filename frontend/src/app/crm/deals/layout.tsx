import { DealCatalogWorkflow } from "@/components/deal-catalog-workflow";
import type { ReactNode } from "react";

export default function DealsLayout({ children }: { children: ReactNode }) {
  return <DealCatalogWorkflow>{children}</DealCatalogWorkflow>;
}
