import { afterEach, expect, it } from "vitest";
import { AUTH_GENERATION_COOKIE_NAME } from "@/lib/auth-generation";
import { openWorkDeal, workPath, workQueryFromParams, workReturnPath } from "@/lib/sales-work-return";

const initialAuth = "a0000000-0000-4000-8000-000000000001";
const otherAuth = "a0000000-0000-4000-8000-000000000002";

afterEach(() => {
  sessionStorage.clear();
  document.cookie = `${AUTH_GENERATION_COOKIE_NAME}=; Max-Age=0; Path=/`;
});

it("restores the exact queue query only for the same deal and session", () => {
  document.cookie = `${AUTH_GENERATION_COOKIE_NAME}=${initialAuth}; Path=/`;
  const query = { view: "planned" as const, page: 11, search: "Клиент + 108", dealId: 108, mobile: "list" as const };
  const url = openWorkDeal(query);
  expect(url).toMatch(/^\/crm\/deals\/108\?workReturn=/);
  const token = new URL(url!, "https://example.invalid").searchParams.get("workReturn")!;
  expect(workReturnPath("108", token)).toBe(workPath(query));
  expect(workReturnPath("109", token)).toBeNull();
  document.cookie = `${AUTH_GENERATION_COOKIE_NAME}=${otherAuth}; Path=/`;
  expect(workReturnPath("108", token)).toBeNull();
});

it("limits restored query parameters to the known queue contract", () => {
  const params = new URLSearchParams({ view: "external", search: "Я".repeat(121), page: "999999", selected: "-7", historyPage: "0" });
  expect(workQueryFromParams(params)).toEqual({ view: "todo", search: "Я".repeat(120), page: 1, dealId: undefined });
});

it("keeps the history page separate from the queue's selection and page", () => {
  const queue = { view: "planned" as const, page: 3, search: "Автопарк", dealId: 108, mobile: "list" as const };
  const location = { ...queue, historyPage: 2 };
  const url = new URL(workPath(location), "https://example.invalid");
  expect(workQueryFromParams(url.searchParams)).toEqual(location);
  url.searchParams.delete("historyPage");
  expect(workQueryFromParams(url.searchParams)).toEqual(queue);
});
