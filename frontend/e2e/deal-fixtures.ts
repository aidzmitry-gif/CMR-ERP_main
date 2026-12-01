import { randomUUID } from "node:crypto";
import { expect, type APIRequestContext } from "@playwright/test";

/** Create the historical price row used by the invoice scenarios. */
export async function seedLegacyDealItem(request: APIRequestContext, dealId: number, skuCode: string) {
  const options = await request.get("/api/sales/skus?for_picker=1");
  expect(options.ok(), await options.text()).toBeTruthy();
  const items = (await options.json()) as { id: number; code: string }[];
  const matches = items.filter(item => item.code === skuCode);
  expect(matches).toHaveLength(1);
  const added = await request.post(`/api/sales/deals/${dealId}/items`, {
    data: { sku_id: matches[0].id, qty: 2, unit_price: 125.5, request_key: randomUUID() },
  });
  expect(added.status(), await added.text()).toBe(201);
}
