"use client";

import { useEffect, useId, useRef, useState } from "react";
import type { DocumentCreateOptions, DocumentCreateResult } from "@/lib/api";
import { fetchContractInvoiceOptions, fetchContractTemplates,
  type ContractInvoiceOption, type ContractInvoiceOptions, type ContractTemplate } from "@/lib/contracts-api";

const money = new Intl.NumberFormat("ru-RU", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
const invoiceKey = (invoice: Pick<ContractInvoiceOption, "document_id" | "version">) =>
  `${invoice.document_id}:${invoice.version}`;
const inputClass = "min-w-0 w-full rounded-lg border border-line bg-surface px-3 py-2 text-ink";
const actionClass = "min-h-10 rounded-lg border border-line px-4 py-2 text-sm font-medium disabled:opacity-50";

export function DealContractPrepare({ dealId, busy, ready, retry, onSubmit, onClose }: {
  dealId: string;
  busy: boolean;
  ready: boolean;
  retry: DocumentCreateOptions | null;
  onSubmit: (options: DocumentCreateOptions) => Promise<DocumentCreateResult | null>;
  onClose: () => void;
}) {
  const id = useId();
  const dialog = useRef<HTMLDialogElement>(null);
  const invoiceInput = useRef<HTMLSelectElement>(null);
  const attempt = useRef(false);
  const [read, setRead] = useState<ContractInvoiceOptions | null>(null);
  const [templates, setTemplates] = useState<ContractTemplate[] | null>(null);
  const [selected, setSelected] = useState(retry?.contract_invoice ? invoiceKey(retry.contract_invoice) : "");
  const [date, setDate] = useState(retry?.contract_date ?? "");
  const [template, setTemplate] = useState(retry?.template_code ?? "");
  const [loadError, setLoadError] = useState("");
  const [submitError, setSubmitError] = useState("");
  const [reload, setReload] = useState(0);
  const [reviewAgain, setReviewAgain] = useState(false);
  const chosen = read?.options.find(item => invoiceKey(item) === selected);
  const reviewToken = chosen?.review_token ?? (!reviewAgain && read?.requires_selection === false ? read.empty_review_token : null);
  const templateCode = template || (templates?.length === 1 ? templates[0].code : "");

  useEffect(() => {
    const node = dialog.current;
    node?.showModal();
    return () => node?.close();
  }, []);

  useEffect(() => {
    const controller = new AbortController();
    const deadline = window.setTimeout(() => {
      controller.abort();
      setLoadError("Не удалось загрузить счета для договора.");
    }, 10_000);
    void fetchContractInvoiceOptions(dealId, controller.signal).then(data => {
      if (controller.signal.aborted) return;
      setRead(data);
      if (!reviewAgain && !retry && data.options.length === 1) setSelected(invoiceKey(data.options[0]));
    }).catch(cause => {
      if (!controller.signal.aborted) setLoadError(cause instanceof Error ? cause.message : "Не удалось загрузить счета.");
    }).finally(() => window.clearTimeout(deadline));
    return () => { controller.abort(); window.clearTimeout(deadline); };
  }, [dealId, reload, reviewAgain, retry]);

  useEffect(() => {
    let current = true;
    void fetchContractTemplates().then(data => { if (current) setTemplates(data); });
    return () => { current = false; };
  }, []);

  useEffect(() => {
    if (reviewAgain && read && !retry) invoiceInput.current?.focus();
  }, [read, reviewAgain, retry]);

  function reloadInvoices() {
    setLoadError("");
    setRead(null);
    setSelected("");
    setReload(value => value + 1);
  }

  async function submit(method = "") {
    if (busy || !ready || attempt.current || (!retry && !reviewToken)) return;
    attempt.current = true;
    setSubmitError("");
    try {
      const result = await onSubmit(retry ?? {
        ...(chosen && { contract_invoice: { document_id: chosen.document_id, version: chosen.version } }),
        expected_invoice_review: reviewToken ?? undefined,
        ...(date && { contract_date: date }),
        ...(method && { template_code: method }),
      });
      if (result?.doc) onClose();
      else if (result?.error) setSubmitError(result.error);
      if (result?.conflict) {
        setReviewAgain(true);
        reloadInvoices();
      }
    } finally {
      attempt.current = false;
    }
  }

  return <dialog ref={dialog} aria-labelledby={`${id}-title`}
    onCancel={event => { event.preventDefault(); if (!busy) onClose(); }}
    className="m-auto max-h-[min(90dvh,48rem)] w-[calc(100%_-_2rem)] max-w-xl overflow-y-auto rounded-2xl border border-line bg-surface p-4 text-ink shadow-xl backdrop:bg-black/40 sm:p-6">
    <div className="flex items-start justify-between gap-3">
      <h2 id={`${id}-title`} className="text-lg font-semibold">Подготовить договор</h2>
      <button type="button" onClick={onClose} disabled={busy} className={actionClass}>Закрыть</button>
    </div>
    <form onSubmit={event => {
      event.preventDefault();
      void submit((event.nativeEvent as SubmitEvent).submitter?.getAttribute("value") ?? "");
    }}>
    <div className="mt-4 space-y-4">
      <div>
        <label htmlFor={`${id}-invoice`} className="mb-1 block text-sm font-semibold">Счёт для договора</label>
        <select id={`${id}-invoice`} ref={invoiceInput} value={selected}
          onChange={event => { setSelected(event.target.value); setSubmitError(""); }}
          aria-describedby={`${id}-hint`} disabled={busy || Boolean(retry) || !read?.options.length} className={inputClass}>
          <option value="">{read?.requires_selection === false && !reviewAgain ? "Без счёта" : "Выберите счёт"}</option>
          {read?.options.map(item => <option key={invoiceKey(item)} value={invoiceKey(item)}>
            {item.number} · версия {item.version} · {money.format(Number(item.invoice_amount))} {item.currency}
          </option>)}
        </select>
        <p className="mt-1 text-xs text-muted" id={`${id}-hint`}>
          {!read ? (loadError ? "" : "Загружаем счета…") : reviewAgain ? "Проверьте обновлённый список и выберите счёт явно."
            : read.options.length === 1 ? "Единственный доступный счёт подставлен автоматически."
            : read.options.length > 1 ? "Выберите номер и версию счёта для этого договора."
            : read.requires_selection ? "Нет доступных версий. Проверьте документы сделки."
            : "У сделки пока нет выпущенного счёта. Можно подготовить договор по данным сделки."}
        </p>
        {loadError && <div className="mt-1 text-sm" role="alert"><p>{loadError}</p>
          <button type="button" onClick={reloadInvoices} className="text-accent-ink underline">Обновить список счетов</button>
        </div>}
      </div>
      {chosen && <div className="rounded-lg bg-sunken p-3 text-sm">
        <p>{chosen.scope === "invoice" ? "По выбранной версии счёта." : "Договор на всю сделку."} Сумма договора{" "}
          <strong className="tabular-nums">{money.format(Number(chosen.contract_amount))} {chosen.currency}</strong>
          {chosen.amount_basis === "agreed_unpriced_specification" && " · сумма согласована по сделке"}</p>
        <ul aria-label="Товары договора" className="mt-1 max-h-32 list-disc overflow-y-auto break-words pl-5">
          {chosen.lines.map((line, index) => <li key={index}>
            {line.name} · {line.quantity.replace(".", ",")} {line.unit}
          </li>)}
        </ul>
      </div>}
      <div>
        <label htmlFor={`${id}-date`} className="mb-1 block text-sm font-semibold">Дата договора</label>
        <input id={`${id}-date`} type="date" min="0001-01-01" max="9999-12-31" value={date}
          onChange={event => setDate(event.target.value)} aria-describedby={`${id}-date-hint`}
          disabled={busy || Boolean(retry)} className={inputClass} />
        <p id={`${id}-date-hint`} className="mt-1 text-xs text-muted">Укажите дату с договора. Если её ещё нет, оставьте поле пустым.</p>
      </div>
      {Boolean(templates && templates.length > 1) && <label className="block text-sm font-semibold">Наш шаблон
        <select value={template} onChange={event => setTemplate(event.target.value)}
          disabled={busy || Boolean(retry)} className={inputClass}>
          <option value="">Выберите шаблон</option>
          {templates?.map(item => <option key={item.code} value={item.code}>{item.name}</option>)}
        </select>
      </label>}
      {submitError && <p role="alert" className="text-sm text-red-600">{submitError}</p>}
      {retry && <p role="alert" className="text-sm text-red-600">
        Создание договора не подтверждено. Повторная проверка использует уже отправленные данные.
      </p>}
      {templates?.length === 0 && !retry && <p className="text-xs text-muted">Наши шаблоны сейчас недоступны.</p>}
      {!ready && !busy && <p role="status" className="text-xs text-muted">Закройте окно и обновите документы сделки.</p>}
    </div>
    <div className="mt-4 flex flex-wrap justify-end gap-2">
      {retry ? <button type="submit" disabled={busy || !ready} className={`${actionClass} bg-accent text-white`}>Проверить результат</button>
        : <>
          <button type="submit" value="" disabled={busy || !ready || !reviewToken}
            className={actionClass}>По форме клиента</button>
          <button type="submit" value={templateCode} disabled={busy || !ready || !reviewToken || !templateCode}
            className={`${actionClass} bg-accent text-white`}>Договор поставки</button>
        </>}
    </div>
    </form>
  </dialog>;
}
