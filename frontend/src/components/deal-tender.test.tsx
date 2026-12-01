import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { DealTender } from "./deal-tender";

const { refresh } = vi.hoisted(() => ({ refresh: vi.fn() }));
vi.mock("next/navigation", () => ({ useRouter: () => ({ refresh }) }));

const now = "2026-11-18T07:00:00Z";
const saved = {
  version: 5, action: "deadline", deadline_at: "2026-11-18T07:15:00Z", deadline_version: 5,
  submitted_at: null, late: false, late_reason: null, correction_reason: null, recorded_at: now, actor: "seller",
};
const fact = { ...saved, version: 9, action: "submit", submitted_at: now };
const context = (deadline: typeof saved | null = saved, submission: typeof fact | null = null) => ({
  stage: submission ? "tn_submitted" : "tn_announced", now, deadline, submission,
  history: [submission, deadline].filter(Boolean), next_before: null,
});
const response = (value: unknown, status = 200) => new Response(JSON.stringify(value), { status });
const body = (call: Parameters<typeof fetch>) => JSON.parse(String(call[1]?.body));

describe("DealTender", () => {
  const fetchMock = vi.fn<typeof fetch>();
  beforeEach(() => {
    document.cookie = `aios_auth_generation=${crypto.randomUUID()}; path=/`;
    vi.stubGlobal("fetch", fetchMock);
    fetchMock.mockReset();
    refresh.mockReset();
  });
  afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

  it("saves Minsk time once, blocks submission until saved, then uses current server time", async () => {
    fetchMock.mockResolvedValueOnce(response(context(null)))
      .mockResolvedValueOnce(response(saved))
      .mockResolvedValueOnce(response(context()))
      .mockResolvedValueOnce(response(fact))
      .mockResolvedValueOnce(response(context(saved, fact)));
    render(<DealTender dealId="42" />);
    const deadline = await screen.findByLabelText("Срок подачи по Минску");
    const submit = screen.getByRole("button", { name: "Отметить подачу" });
    expect(submit).toBeDisabled();
    fireEvent.change(deadline, { target: { value: "2026-11-18T10:15" } });
    expect(submit).toBeDisabled();
    fireEvent.click(screen.getByRole("button", { name: "Сохранить срок" }));
    await waitFor(() => expect(submit).toBeEnabled());
    expect(body(fetchMock.mock.calls[1])).toMatchObject({
      action: "deadline", deadline_at: "2026-11-18T07:15:00.000Z", expected_deadline_version: null,
    });
    fireEvent.click(submit);
    await screen.findByText(/Подана в срок/);
    const sent = body(fetchMock.mock.calls[3]);
    expect(sent).toMatchObject({ action: "submit", expected_deadline_version: 5 });
    expect(sent).not.toHaveProperty("submitted_at");
    await waitFor(() => expect(refresh).toHaveBeenCalledOnce());
  });

  it("resends the same frozen command after a missing confirmation and opens the correction and history", async () => {
    fetchMock.mockResolvedValueOnce(response(context()))
      .mockResolvedValueOnce(response({}, 503))
      .mockResolvedValueOnce(response(fact))
      .mockResolvedValueOnce(response(context(saved, fact)));
    render(<DealTender dealId="42" />);
    fireEvent.click(await screen.findByRole("button", { name: "Отметить подачу" }));
    await screen.findByRole("alert");
    expect(screen.getByRole("button", { name: "Отметить подачу" })).toBeDisabled();
    fireEvent.click(screen.getByRole("button", { name: "Повторить подтверждение" }));
    await waitFor(() => expect(screen.getByRole("button", { name: "Исправить время подачи" })).toBeEnabled());
    expect(body(fetchMock.mock.calls[1])).toEqual(body(fetchMock.mock.calls[2]));
    fireEvent.click(screen.getByRole("button", { name: "Исправить время подачи" }));
    expect(screen.getByLabelText("Причина исправления")).toBeRequired();
    expect(screen.getByRole("button", { name: "Сохранить исправление" })).toBeDisabled();
    expect(screen.getByText("История подачи и срока")).toBeInTheDocument();
  });

  it.each([
    { edited: false, expected: "2026-11-18T07:15:00.000001Z" },
    { edited: true, expected: "2026-11-18T07:15:00.000Z" },
  ])("preserves recorded precision until the time input is edited ($edited)", async ({ edited, expected }) => {
    const submission = { ...fact, submitted_at: "2026-11-18T07:15:00.000001Z", late: true, late_reason: "Ожидали квитанцию" };
    fetchMock.mockResolvedValueOnce(response({
      ...context(saved), stage: "tn_submitted", submission, history: [submission, saved],
    })).mockResolvedValueOnce(response({}, 503));
    render(<DealTender dealId="42" />);
    fireEvent.click(await screen.findByRole("button", { name: "Исправить время подачи" }));
    expect(screen.getByRole("textbox", { name: "Причина опоздания" })).toBeRequired();
    if (edited) {
      const time = screen.getByLabelText("Фактическое время подачи по Минску");
      fireEvent.change(time, { target: { value: "2026-11-18T10:14:59" } });
      fireEvent.change(time, { target: { value: "2026-11-18T10:15" } });
      expect(screen.queryByRole("textbox", { name: "Причина опоздания" })).not.toBeInTheDocument();
    }
    fireEvent.change(screen.getByLabelText("Причина исправления"), { target: { value: "Сверено с квитанцией" } });
    fireEvent.click(screen.getByRole("button", { name: "Сохранить исправление" }));
    await screen.findByRole("alert");
    expect(body(fetchMock.mock.calls[1])).toMatchObject({
      action: "correct", expected_submission_version: submission.version, submitted_at: expected,
    });
  });

  it("keeps drafts by deal and blocks saving one based on a superseded version", async () => {
    fetchMock.mockResolvedValueOnce(response(context()))
      .mockResolvedValueOnce(response(context(null)))
      .mockResolvedValueOnce(response(context({ ...saved, version: 7, deadline_at: "2026-11-18T07:30:00Z" })));
    const view = render(<DealTender key="42" dealId="42" />);
    fireEvent.change(await screen.findByLabelText("Срок подачи по Минску"), { target: { value: "2026-11-18T10:45" } });
    view.rerender(<DealTender key="43" dealId="43" />);
    expect(await screen.findByLabelText("Срок подачи по Минску")).toHaveValue("");
    view.rerender(<DealTender key="42" dealId="42" />);
    expect(await screen.findByLabelText("Срок подачи по Минску")).toHaveValue("2026-11-18T10:45");
    expect(screen.getByRole("button", { name: "Сохранить срок" })).toBeDisabled();
    fireEvent.click(screen.getByRole("button", { name: "Взять сохранённый срок" }));
    expect(screen.getByLabelText("Срок подачи по Минску")).toHaveValue("2026-11-18T10:30");
    expect(screen.getByRole("button", { name: "Отметить подачу" })).toBeEnabled();
  });

  it.each([
    { taskRequired: true, canEdit: true, shortcut: false },
    { taskRequired: false, canEdit: false, shortcut: false },
    { taskRequired: false, canEdit: true, shortcut: true },
  ])("offers an editable next step only when it resolves the refusal ($taskRequired, $canEdit)", async ({
    taskRequired, canEdit, shortcut,
  }) => {
    fetchMock.mockResolvedValueOnce(response(context())).mockResolvedValueOnce(response({
      detail: {
        code: "crm_deal_rule_fields_required", fieldId: "nextStep", taskRequired,
        message: taskRequired ? "Выберите действующую задачу этой сделки" : "Заполните поле «Следующий шаг»",
      },
    }, 422));
    render(<DealTender dealId="42" canOpenEditor rules={{
      version: 1, stage_available: true, can_edit: canEdit, required: [], hidden: [], problems: [],
    }} />);
    fireEvent.click(await screen.findByRole("button", { name: "Отметить подачу" }));
    expect(await screen.findByRole("alert")).toBeInTheDocument();
    expect(Boolean(screen.queryByRole("button", { name: "Заполнить поля" }))).toBe(shortcut);
  });
});
