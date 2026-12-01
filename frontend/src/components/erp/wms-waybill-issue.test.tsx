import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { WmsWaybillIssue } from "./wms-waybill-issue";

const scope = { organizationId: 1, documentId: 3, sourceKey: "d269a495-b311-41dd-ba32-fc93c73c3f85" };
const digest = "a".repeat(64);
const confirmed = {
  confirmation_id: 10, revision: 1, digest, state: "document_confirmed", act_id: null,
  cargo: {
    organization_id: 1, deal_id: 2, document_id: 3, document_version: 1, content_sha256: digest,
    source_key: scope.sourceKey, operation_date: "2026-11-19",
    lines: [{ line_no: 1, sku_code: "УЧ-ТТН", warehouse: "Минск", qty: "1.00" }],
  },
  packaging: { places: 2, gross_mass_kg: "12.550" },
  paper: { kind: "tn", series: "АБ", number: "01", state: "registered", registration_id: 11, digest },
  electronic: null, may_issue: true, may_correct_packaging: false, request_key: scope.sourceKey,
  waybill_digest: digest, waybill_reference: "ТН АБ 01",
  execution_context: {
    version: 2, installation_revision: 1, expected_principal: "app_user:1",
    installation_request_id: "synthetic-installation", organization_unp: "190000001",
  },
};

afterEach(() => vi.unstubAllGlobals());

it("guides warehouse staff to prepare stale cargo again without offering issue or repacking", async () => {
  const message = "Остаток по счёту изменился. Отмените регистрацию в бухгалтерии и подготовьте груз заново.";
  vi.stubGlobal("fetch", vi.fn().mockResolvedValue(Response.json({
    ...confirmed, state: "blocked", cargo_block_reason: message, may_issue: false, may_correct_packaging: false,
  })));
  render(<WmsWaybillIssue scope={scope} />);
  expect(await screen.findByText(message)).toBeVisible();
  expect(screen.queryByRole("button", { name: "Подтвердить выдачу товара" })).toBeNull();
  expect(screen.queryByRole("button", { name: "Исправить массу и места" })).toBeNull();
});

it("shows why an accepted electronic waybill cannot be used without offering issue", async () => {
  const message = "Суммы или реквизиты отгрузки изменились. Сверьте и оформите электронную ТТН‑1 заново.";
  vi.stubGlobal("fetch", vi.fn().mockResolvedValue(Response.json({
    ...confirmed, state: "blocked", paper: null, may_issue: false, may_correct_packaging: true,
    electronic: { number: "001", state: "accepted", submission_id: 12, attempt_digest: digest, release_block_reason: message },
    waybill_reference: "Электронная ТТН-1 № 001",
  })));
  render(<WmsWaybillIssue scope={scope} />);
  expect(await screen.findByText(message, { exact: false })).toBeVisible();
  expect(screen.queryByRole("button", { name: "Подтвердить выдачу товара" })).toBeNull();
  expect(screen.getByRole("button", { name: "Исправить массу и места" })).toBeVisible();
});

it("refreshes an open release after the paper blank is revoked", async () => {
  const reason = "Бланк не подтверждён для этого юрлица и даты накладной. Сверьте его по реестру.";
  const fetcher = vi.fn()
    .mockResolvedValueOnce(Response.json(confirmed))
    .mockResolvedValueOnce(Response.json({ detail: reason }, { status: 409 }))
    .mockResolvedValueOnce(Response.json({
      ...confirmed, state: "blocked", may_issue: false,
      paper: { ...confirmed.paper, release_block_reason: reason },
    }));
  vi.stubGlobal("fetch", fetcher);

  render(<WmsWaybillIssue scope={scope} />);
  fireEvent.click(await screen.findByRole("button", { name: "Подтвердить выдачу товара" }));
  expect(await screen.findByText("Выдача по бланку заблокирована")).toBeVisible();
  expect(screen.getByText(reason, { exact: false })).toHaveTextContent("ТН АБ 01");
  expect(screen.queryByRole("button", { name: "Подтвердить выдачу товара" })).toBeNull();
  expect(screen.queryByText(/Внутренний акт WMS/)).toBeNull();
  expect(fetcher).toHaveBeenCalledTimes(3);
});

it("shows the field required for shipment and retries the same cargo after correction", async () => {
  const message = "Заполните поле «Крайняя дата отгрузки». Исправьте данные в карточке сделки и повторите выдачу товара.";
  const issued = { ...confirmed, state: "issued", act_id: 21, may_issue: false };
  const fetcher = vi.fn()
    .mockResolvedValueOnce(Response.json(confirmed))
    .mockResolvedValueOnce(Response.json({ detail: { code: "shipment_deal_fields_required", message } }, { status: 422 }))
    .mockResolvedValueOnce(Response.json(confirmed))
    .mockResolvedValueOnce(Response.json({
      state: "issued", confirmation_id: 10, act_id: 21, source_key: scope.sourceKey,
    }, { status: 201 }))
    .mockResolvedValueOnce(Response.json(issued));
  vi.stubGlobal("fetch", fetcher);

  render(<WmsWaybillIssue scope={scope} />);
  const issue = await screen.findByRole("button", { name: "Подтвердить выдачу товара" });
  fireEvent.click(issue);
  expect(await screen.findByRole("alert")).toHaveTextContent(message);
  expect(screen.queryByText(/Внутренний акт WMS/)).toBeNull();
  fireEvent.click(issue);
  expect(await screen.findByText("Внутренний акт WMS № 21")).toBeVisible();
  expect(screen.queryByRole("alert")).toBeNull();
  expect(fetcher.mock.calls[3]?.[0]).toBe(fetcher.mock.calls[1]?.[0]);
  expect(fetcher.mock.calls[3]?.[1].body).toBe(fetcher.mock.calls[1]?.[1].body);
});

it.each(["saved", "saved and issued", "unchanged", "access revoked"] as const)(
  "preserves a packaging correction during connection loss and reconciles %s",
  async outcome => {
    const open = { ...confirmed, state: "needs_document", may_issue: false, may_correct_packaging: true,
      paper: null, waybill_digest: null, waybill_reference: null };
    const lost = new TypeError("Failed to fetch");
    const fetcher = vi.fn()
      .mockResolvedValueOnce(Response.json(open))
      .mockResolvedValueOnce(Response.json({}, { status: 404 }))
      .mockRejectedValueOnce(lost)
      .mockRejectedValueOnce(lost)
      .mockImplementation(async () => Response.json({}, { status: 404 }));
    vi.stubGlobal("fetch", fetcher);
    render(<WmsWaybillIssue scope={scope} />);

    fireEvent.click(await screen.findByRole("button", { name: "Исправить массу и места" }));
    fireEvent.change(screen.getByLabelText("Число мест"), { target: { value: "3" } });
    fireEvent.change(screen.getByLabelText("Масса брутто, кг"), { target: { value: "13,250" } });
    fireEvent.change(screen.getByLabelText("Причина исправления"), { target: { value: "Перевзвесили груз" } });
    fireEvent.click(screen.getByRole("button", { name: "Сохранить исправление" }));

    expect(await screen.findByRole("alert")).toHaveTextContent("Обновить статус");
    expect(screen.getByLabelText("Число мест")).toHaveValue("3");
    expect(screen.getByLabelText("Масса брутто, кг")).toHaveValue("13,250");
    expect(screen.getByLabelText("Причина исправления")).toHaveValue("Перевзвесили груз");
    expect(screen.getByRole("button", { name: "Сохранить исправление" })).toBeDisabled();
    const firstBody = JSON.parse(fetcher.mock.calls[2][1].body);
    const corrected = { ...open, confirmation_id: 11, revision: 2, digest: "b".repeat(64),
      request_key: firstBody.request_key, packaging: { places: 3, gross_mass_kg: "13.250" } };
    const issued = { ...corrected, state: "issued", act_id: 21, may_correct_packaging: false };
    fetcher.mockResolvedValueOnce(outcome === "access revoked"
      ? Response.json({}, { status: 403 })
      : Response.json(outcome === "unchanged" ? open : outcome === "saved and issued" ? issued : corrected));
    fireEvent.click(screen.getByRole("button", { name: "Обновить статус" }));
    expect(fetcher.mock.calls[4][1].method).toBeUndefined();

    if (outcome === "access revoked") {
      expect(await screen.findByRole("alert")).toHaveTextContent("Нет права");
      expect(screen.queryByLabelText("Масса брутто, кг")).not.toBeInTheDocument();
      return;
    }
    if (outcome === "unchanged") {
      expect(screen.getByLabelText("Масса брутто, кг")).toHaveValue("13,250");
      const save = await screen.findByRole("button", { name: "Сохранить исправление" });
      await waitFor(() => expect(save).toBeEnabled());
      fireEvent.change(screen.getByLabelText("Масса брутто, кг"), { target: { value: "13,25" } });
      fetcher.mockResolvedValueOnce(Response.json({ ...corrected, state: "cargo_confirmed", previous_digest: digest }))
        .mockResolvedValueOnce(Response.json(corrected));
      fireEvent.click(save);
      expect(JSON.parse(fetcher.mock.calls[5][1].body)).toEqual(firstBody);
    }
    expect(await screen.findByText(/Исправление сохранено/)).toBeVisible();
    if (outcome === "saved and issued") {
      expect(screen.getByText("Товар выдан")).toBeVisible();
      expect(screen.queryByText(/оформите накладную по новой редакции/)).not.toBeInTheDocument();
    }
    expect(screen.getByText("Мест 3 · масса брутто 13,250 кг")).toBeVisible();
    expect(screen.queryByRole("button", { name: "Подтвердить выдачу товара" })).not.toBeInTheDocument();
  },
);
