import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

import { TreasuryPaymentPlan } from "./treasury-payment-plan";

afterEach(() => vi.unstubAllGlobals());

function deferred<T>() {
  let resolve!: (value: T | PromiseLike<T>) => void;
  const promise = new Promise<T>(next => { resolve = next; });
  return { promise, resolve };
}

const plan = {
  expense_entry_id: 41,
  plan_id: "supplier-plan-1",
  revision: 1,
  status: "approved",
  amount: "10.00",
  currency: "BYN" as const,
  bank_mapping_id: 3,
  planned_on: "2026-12-07",
  rate: null,
  rate_scale: null,
  rate_date: null,
  rate_source: null,
};

const scheduleResponse = (paymentPlan: typeof plan, canRevisePaymentPlans: boolean) => ({
  ok: true,
  json: async () => ({
    payment_plans: [paymentPlan],
    access: { can_revise_payment_plans: canRevisePaymentPlans },
  }),
});

it("shows the new date and draft status while the schedule refresh is pending", async () => {
  const receipt = {
    expense_entry_id: plan.expense_entry_id,
    plan_id: plan.plan_id,
    revision: 2,
    planned_on: "2026-12-09",
    state: "planned",
  };
  const savedPlan = { ...plan, revision: receipt.revision, planned_on: receipt.planned_on, status: "planned" };
  const pendingRefresh = deferred<Awaited<ReturnType<typeof scheduleResponse>>>();
  let scheduleReads = 0;
  const fetchMock = vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    if (init?.method === "PUT") return Promise.resolve({ ok: true, json: async () => receipt });
    if (url.endsWith("/supplier-expense-calendar/payment-plans?as_of=2026-12-03")) {
      scheduleReads += 1;
      return scheduleReads === 1
        ? Promise.resolve(scheduleResponse(plan, true))
        : pendingRefresh.promise;
    }
    throw new Error(`Unexpected request ${init?.method ?? "GET"} ${url}`);
  });
  vi.stubGlobal("fetch", fetchMock);

  render(<TreasuryPaymentPlan root="/api/accounting/organizations/1" entryId={41} date="2026-12-03" today="2026-12-03" />);

  const originalDate = "07.12.2026 · 10,00 BYN · Утверждён";
  const savedDate = "09.12.2026 · 10,00 BYN · Черновик";
  expect(await screen.findByText(originalDate, { exact: true })).toBeInTheDocument();

  fireEvent.click(screen.getByRole("button", { name: "Перенести ожидаемую дату" }));
  fireEvent.change(screen.getByLabelText("Новая ожидаемая дата"), { target: { value: savedPlan.planned_on } });
  fireEvent.change(screen.getByLabelText("Причина"), { target: { value: "Поставщик согласовал перенос" } });
  fireEvent.click(screen.getByRole("button", { name: "Сохранить ожидаемую дату" }));

  try {
    expect(await screen.findByRole("status")).toHaveTextContent("Ожидаемая дата обновлена: 09.12.2026. Версия 2.");
    await waitFor(() => expect(scheduleReads).toBe(2));
    expect(screen.getByText(savedDate, { exact: true })).toBeInTheDocument();
    expect(screen.queryByText(originalDate, { exact: true })).not.toBeInTheDocument();
    expect(fetchMock).toHaveBeenCalledTimes(3);
  } finally {
    await act(async () => pendingRefresh.resolve(scheduleResponse(savedPlan, true)));
  }
});
