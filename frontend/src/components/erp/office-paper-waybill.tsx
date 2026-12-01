"use client";

import { useEffect, useRef, useState } from "react";
import { Button } from "@/components/ui/button";
import type { Scope } from "@/lib/invoice-physical-shipment-api";
import {
  accountingWaybillIdentity, changePaperHandoff, officePaperCargo, officePaperHandoff, paperBlankOptions,
  paperWaybillPreviewHref, registerWaybill, savePaperBlankCheck, warehouseCargoHref,
  type AccountingWaybillIdentity, type PaperDraft, type PaperKind, type PaperTransport, type PrintLayout,
} from "@/lib/waybill-workflow-api";

const names = { tn: "ТН‑2", ttn: "ТТН‑1" };
const field = "block min-h-10 w-full min-w-0 rounded-md border border-line bg-surface px-3 py-2";
const link = "inline-flex min-h-10 items-center text-accent underline";
const transportFields = [
  ["carrier", "Перевозчик", 120], ["vehicle", "Автомобиль и госномер", 80],
  ["driver", "Водитель", 80], ["trip", "Номер путевого листа", 40],
  ["loading", "Адрес погрузки", 120], ["destination", "Адрес разгрузки", 120],
] as const;
const emptyAuthority = { number: "", document_date: "", issuer: "" };
const none = "";
const localDate = (value: string) => value.split("-").reverse().join(".");
const message = (cause: unknown) => cause instanceof Error ? cause.message : "Не удалось выполнить действие. Обновите статус.";
const blankKey = (value: { series: string; number: string }) => `${value.series} ${value.number}`;
type CargoData = Awaited<ReturnType<typeof officePaperCargo>>;
type Handoff = Awaited<ReturnType<typeof officePaperHandoff>>;

export function OfficePaperWaybill({ scope, sourceKey }: { scope: Scope; sourceKey: string }) {
  return <LoadOfficePaperWaybill key={`${scope.organization_id}:${scope.deal_id}:${scope.document_id}:${sourceKey}`}
    {...scope} sourceKey={sourceKey} />;
}

function LoadOfficePaperWaybill({ organization_id, document_id, deal_id, sourceKey }: Scope & { sourceKey: string }) {
  const scope = { organization_id, document_id, deal_id };
  const [data, setData] = useState<(CargoData & { identity: AccountingWaybillIdentity; handoff: Handoff | null }) | null>(null);
  const [loadError, setLoadError] = useState("");
  const [refresh, setRefresh] = useState(0);

  useEffect(() => {
    const controller = new AbortController();
    const signal = controller.signal;
    const scope = { organization_id, document_id, deal_id };
    async function load() {
      const identity = await accountingWaybillIdentity(scope, signal, sourceKey);
      const cargo = await officePaperCargo(scope, identity, sourceKey, signal);
      const handoff = cargo.row.state === "needs_document" ? await officePaperHandoff(scope, cargo.row, signal) : null;
      if (!signal.aborted) setData({ ...cargo, identity, handoff });
    }
    void load().catch(cause => { if (!signal.aborted) setLoadError(message(cause)); });
    return () => controller.abort();
  }, [organization_id, document_id, deal_id, sourceKey, refresh]);

  function reload() {
    setLoadError("");
    setData(null);
    setRefresh(value => value + 1);
  }

  return <section aria-label="Оформление бумажной накладной" className="mx-auto w-full min-w-0 max-w-5xl space-y-4 p-3 sm:p-5">
    <header><h1 className="text-xl font-semibold">Оформление накладной</h1>
      <p className="text-sm text-muted">Сделка № {deal_id} · счёт № {document_id}</p></header>
    {loadError ? <div className="space-y-2"><p role="alert">{loadError}</p><Button onClick={reload}>Обновить статус</Button></div>
      : !data ? <p role="status">Загрузка подтверждённого груза…</p>
        : <OfficePaperForm scope={scope} {...data} onReload={reload} />}
  </section>;
}

function OfficePaperForm({ scope, row, recipient, identity, handoff, onReload }: CargoData & {
  scope: Scope; identity: AccountingWaybillIdentity; handoff: Handoff | null; onReload: () => void;
}) {
  const [saved, setSaved] = useState(handoff?.saved);
  const [kind, setKind] = useState<PaperKind>(saved?.blank.kind ?? "tn");
  const [layout, setLayout] = useState<PrintLayout>(handoff?.selection?.layout ?? "inline");
  const [assignee, setAssignee] = useState(handoff?.selection?.assignee_id.toString() ?? none);
  const [transport, setTransport] = useState<PaperTransport>(() => ({
    carrier: saved?.carrier ?? "", vehicle: saved?.vehicle ?? "", driver: saved?.driver ?? "",
    trip: saved?.trip ?? "", loading: saved?.loading ?? "", destination: saved?.destination ?? recipient.address ?? "",
  }));
  const [contactId, setContactId] = useState(saved?.handover?.recipient_contact?.id ?? recipient.suggested_contact_id);
  const [authority, setAuthority] = useState(saved?.handover?.authority ?? emptyAuthority);
  const [revision, setRevision] = useState(handoff?.revision ?? 0);
  const [active, setActive] = useState(Boolean(handoff?.selection?.matches_cargo));
  const [otherDraft, setOtherDraft] = useState(active && !saved);
  const [options, setOptions] = useState<Awaited<ReturnType<typeof paperBlankOptions>> | null>(null);
  const [selectedBlank, setSelectedBlank] = useState(saved ? blankKey(saved.blank) : none);
  const [prefix, setPrefix] = useState("");
  const [registry, setRegistry] = useState(false);
  const [checkList, setCheckList] = useState(0);
  const [details, setDetails] = useState(false);
  const [opened, setOpened] = useState(active && Boolean(saved));
  const [reference, setReference] = useState("");
  const [busy, setBusy] = useState(false);
  const [stale, setStale] = useState(false);
  const [error, setError] = useState("");
  const [blankError, setBlankError] = useState("");
  const command = useRef<AbortController | null>(null);
  const retry = useRef<{ payload: string; id: string } | null>(null);
  const detailsRef = useRef<HTMLDivElement>(null);
  const registerRef = useRef<HTMLInputElement>(null);
  const operationDate = row.cargo.operation_date;
  const warehouse = warehouseCargoHref(scope.document_id, row.cargo.source_key);
  const signer = recipient.contacts.find(person => person.id === contactId);
  const blank = active ? saved?.blank : options?.options.find(option => blankKey(option) === selectedBlank);
  const authorityPresent = Boolean(authority.number.trim() || authority.document_date || authority.issuer.trim());
  const authorityReady = !authorityPresent || Boolean(authority.number.trim() && authority.issuer.trim()
    && authority.document_date && authority.document_date <= operationDate);
  const transportReady = kind === "tn" || transportFields.every(([key, , limit]) =>
    transport[key].trim().length > 0 && transport[key].trim().length <= limit);
  const name = names[kind];
  const paperDraft: PaperDraft | null = blank && recipient.address && transportReady && authorityReady
    ? { blank: { series: blank.series, number: blank.number, kind, document_date: operationDate },
      ...(kind === "ttn" ? transport : {}),
      ...(signer || authorityPresent ? { handover: {
        ...(signer ? { recipient_contact: signer } : {}),
        ...(authorityPresent ? { authority: { ...authority, kind: "power_of_attorney" as const } } : {}),
      } } : {}),
    } : null;
  const currentDraft = active && saved ? saved : paperDraft;

  useEffect(() => () => command.current?.abort(), []);
  useEffect(() => {
    if (row.state !== "needs_document" || active) return;
    const controller = new AbortController();
    const signal = controller.signal;
    const timer = setTimeout(() => {
      void paperBlankOptions({ organization_id: scope.organization_id, document_id: scope.document_id, deal_id: scope.deal_id },
        row, kind, signal, prefix).then(data => {
        if (signal.aborted) return;
        setOptions(data);
        setBlankError("");
        setSelectedBlank(old => data.options.some(option => blankKey(option) === old) ? old
          : data.suggested ? blankKey(data.suggested) : none);
      }).catch(cause => { if (!signal.aborted) setBlankError(message(cause)); });
    }, prefix ? 160 : 0);
    return () => { clearTimeout(timer); controller.abort(); };
  }, [scope.organization_id, scope.deal_id, scope.document_id, row, kind, prefix, checkList, active]);

  function attemptKey(payload: unknown) {
    const body = JSON.stringify(payload);
    if (retry.current?.payload !== body) retry.current = { payload: body, id: crypto.randomUUID() };
    return retry.current.id;
  }

  async function run(action: (signal: AbortSignal) => Promise<void>, refreshOnFailure = false) {
    if (command.current) return;
    const controller = new AbortController();
    command.current = controller;
    setBusy(true);
    setError("");
    try { await action(controller.signal); }
    catch (cause) {
      if (!controller.signal.aborted) {
        setError(message(cause));
        if (refreshOnFailure) setStale(true);
      }
    } finally {
      command.current = null;
      if (!controller.signal.aborted) setBusy(false);
    }
  }

  const changeDraft = () => {
    if (opened) setOpened(false);
    setReference("");
  };
  const showDetails = () => {
    setDetails(true);
    requestAnimationFrame(() => detailsRef.current?.querySelector<HTMLElement>("[data-next-field]")?.focus());
  };

  const printHref = paperWaybillPreviewHref(scope, row, kind) + `&layout=${layout}`;
  const ready = Boolean(currentDraft) && !otherDraft && !stale;
  const status = row.state !== "needs_document" ? row.state === "issued" ? "Товар выдан"
    : row.state === "document_confirmed" ? "Накладная зарегистрирована. Склад может выдать товар."
      : row.cargo_block_reason ?? "Оформление по этому грузу недоступно."
    : stale ? "Обновите статус груза"
      : otherDraft ? "Передача уже создана. Чтобы изменить форму, отзовите её."
        : active ? "Передано сотруднику склада на печать"
          : opened ? "Подтвердите подпись на бумажном экземпляре"
            : !recipient.address ? "Дополните адрес получателя и откройте актуальный груз"
              : !transportReady ? "Заполните фактические данные перевозки"
                : !authorityReady ? "Проверьте номер, дату и кем выдана доверенность"
                  : !options ? blankError || "Загрузка проверенных бланков…"
                    : !blank ? "Выберите проверенный бланк или запишите результат сверки"
                      : "Реквизиты готовы к печати";

  return <>
    <div className="grid min-w-0 gap-3 rounded-xl border border-line bg-surface p-4 sm:grid-cols-3">
      <div className="min-w-0 break-words"><div className="text-sm text-muted">Получатель</div>
        <strong>{recipient.name}</strong>{recipient.branch_name && <p>{recipient.branch_name}</p>}
        <p>{recipient.address || "Адрес отсутствует"}</p></div>
      <div><div className="text-sm text-muted">Бланк</div>
        <strong>{row.paper?.state === "registered" ? `${names[row.paper.kind]} ${blankKey(row.paper)}` : blank ? `${name} ${blankKey(blank)}` : "Требуется выбор"}</strong>
        <p>{localDate(operationDate)}</p></div>
      <div><div className="text-sm text-muted">Груз № {row.confirmation_id} · редакция {row.revision}</div>
        <strong>{row.packaging.places} мест · {row.packaging.gross_mass_kg.replace(".", ",")} кг</strong></div>
    </div>
    <div className="space-y-3 rounded-xl border border-line bg-surface p-4">
      <h2 className="font-semibold">Следующее действие</h2>
      <p role="status">{status}</p>
      {error && <p role="alert" className="break-words">{error}</p>}
      {row.state !== "needs_document" ? <div className="flex flex-wrap gap-3">
        {row.paper?.state === "registered" && <a className={link} target="_blank" rel="noreferrer"
          href={paperWaybillPreviewHref(scope, row, row.paper.kind)}>Печатная форма зарегистрированной накладной</a>}
        {row.state === "document_confirmed" && <a className={link} href={warehouse}>Открыть выдачу на складе</a>}
        {row.act_id && <span>Акт выдачи № {row.act_id}</span>}
      </div> : stale ? <Button onClick={onReload}>Обновить статус</Button>
        : <>
          <fieldset disabled={active || busy} className="grid min-w-0 gap-3 sm:grid-cols-3">
            <label>Вид накладной<select className={field} value={kind} onChange={event => {
              setKind(event.target.value as PaperKind);
              setOptions(null); setSelectedBlank(none); setPrefix(""); setRegistry(false); changeDraft();
            }}><option value="tn">ТН‑2</option><option value="ttn">ТТН‑1</option></select></label>
            <label>Вариант печати<select className={field} value={layout} onChange={event => {
              setLayout(event.target.value as PrintLayout); changeDraft();
            }}><option value="inline">Без приложения</option><option value="appendix">С приложением</option></select></label>
            <label>Кто печатает<select className={field} value={assignee} onChange={event => {
              setAssignee(event.target.value); changeDraft();
            }}><option value={none}>Офис-менеджер</option>
              {handoff?.assignees.map(person => <option key={person.id} value={person.id}>{person.full_name} · склад</option>)}
            </select></label>
          </fieldset>
          {active ? <div className="flex flex-wrap gap-2">
            {!otherDraft && <a href={warehouse} className={link}>Открыть груз на складе</a>}
            <Button variant="secondary" className="max-w-full !whitespace-normal" disabled={busy} onClick={() => void run(async signal => {
              const result = await changePaperHandoff(scope, row, revision, null, signal, attemptKey({ revision, revoke: true }));
              setRevision(result); setActive(false); setSaved(null); setOtherDraft(false);
              changeDraft(); showDetails();
            }, true)}>Отозвать передачу и изменить</Button>
          </div> : !ready ? <Button disabled={busy || !recipient.address} onClick={showDetails}>Проверить реквизиты</Button>
            : assignee ? <Button disabled={busy} onClick={() => void run(async signal => {
              if (!paperDraft) return;
              const selection = { assignee_id: Number(assignee), layout, draft: paperDraft };
              const result = await changePaperHandoff(scope, row, revision, selection, signal, attemptKey({ revision, selection }));
              setRevision(result); setSaved(paperDraft); setActive(true); setOpened(true); setDetails(false);
            }, true)}>Передать на печать</Button>
              : <form method="post" action={printHref} target="_blank" rel="noopener" onSubmit={() => {
                setOpened(true);
                requestAnimationFrame(() => registerRef.current?.focus());
              }}>
                <input type="hidden" name="transport" value={JSON.stringify(currentDraft)} />
                <Button type="submit" variant={opened ? "secondary" : "primary"} disabled={busy}>Открыть печать</Button>
              </form>}
          {opened && ready && <form className="space-y-2 border-t border-line pt-3" onSubmit={event => {
            event.preventDefault();
            if (!reference.trim() || !currentDraft) return;
            void run(async signal => {
              const { blank, handover, ...carriage } = currentDraft;
              const basis = { series: blank.series, number: blank.number, reference: reference.trim(), handover };
              const registration = blank.kind === "tn" ? { ...basis, kind: "tn" as const }
                : { ...basis, kind: "ttn" as const, transport: carriage as PaperTransport };
              await registerWaybill(scope, identity, row, registration, attemptKey(registration), signal);
              onReload();
            });
          }}>
            <label className="block">Где хранится подписанный оригинал
              <input className={field} ref={registerRef} required maxLength={1000} value={reference}
                placeholder="Например, папка отгрузок за сентябрь" onChange={event => setReference(event.target.value)} /></label>
            <p className="text-sm text-muted">Подтвердите после того, как бумажный экземпляр подписан.</p>
            <Button type="submit" className="max-w-full !whitespace-normal" disabled={busy || !reference.trim()}>Подтвердить подпись и зарегистрировать</Button>
          </form>}
          {!active && <div ref={detailsRef}>
            <button type="button" className={link} aria-expanded={details} onClick={() => setDetails(!details)}>
              {details ? "Свернуть реквизиты" : "Показать и изменить реквизиты"}</button>
            {details && <fieldset disabled={busy} className="mt-2 min-w-0 space-y-3">
              {kind === "ttn" && <fieldset className="grid min-w-0 gap-2 sm:grid-cols-2">
                <legend className="mb-2 font-semibold">Фактические данные перевозки</legend>
                {transportFields.map(([key, label, limit]) => <label key={key}>{label}
                  <input className={field} maxLength={limit} value={transport[key]}
                    data-next-field={!transportReady && key === transportFields.find(([key]) => !transport[key].trim())?.[0] ? "" : undefined}
                    onChange={event => { setTransport({ ...transport, [key]: event.target.value }); changeDraft(); }} /></label>)}
              </fieldset>}
              {recipient.contacts.length > 0 && <label className="block">Представитель получателя
                <select className={field} value={contactId ?? none} onChange={event => {
                  setContactId(Number(event.target.value) || null); changeDraft();
                }}><option value={none}>Не указан</option>
                  {recipient.contacts.map(person => <option key={person.id} value={person.id}>{person.full_name}</option>)}
                </select></label>}
              <details><summary className="cursor-pointer">Доверенность, если используется</summary>
                <div className="mt-2 grid gap-2 sm:grid-cols-3">
                  <label>Номер<input className={field} maxLength={80} value={authority.number}
                    onChange={event => { setAuthority({ ...authority, number: event.target.value }); changeDraft(); }} /></label>
                  <label>Дата<input className={field} type="date" max={operationDate} value={authority.document_date}
                    onChange={event => { setAuthority({ ...authority, document_date: event.target.value }); changeDraft(); }} /></label>
                  <label>Кем выдана<input className={field} maxLength={160} value={authority.issuer}
                    onChange={event => { setAuthority({ ...authority, issuer: event.target.value }); changeDraft(); }} /></label>
                </div></details>
              <div className="grid gap-2 sm:grid-cols-2">
                <label>Проверенный бланк<select className={field} value={selectedBlank} data-next-field={transportReady ? "" : undefined}
                  onChange={event => { setSelectedBlank(event.target.value); changeDraft(); }}>
                  <option value={none}>Выберите бланк</option>
                  {options?.options.map(option => <option key={blankKey(option)}>{blankKey(option)}</option>)}
                </select></label>
                <label>Поиск по началу номера<input className={field} inputMode="numeric" maxLength={32} value={prefix}
                  onChange={event => { setOptions(null); setPrefix(event.target.value.replace(/\D/g, "")); changeDraft(); }} /></label>
              </div>
              {options?.more && <p className="text-sm text-muted">Уточните начало номера, чтобы увидеть нужный бланк.</p>}
              {blankError && <p role="alert">{blankError}</p>}
              <button type="button" className={link} aria-expanded={registry} onClick={() => setRegistry(!registry)}>Записать ответ реестра</button>
              {registry && <BlankCheck key={kind} busy={busy} onSave={(selection, evidence) => void run(async signal => {
                const blank = { ...selection, kind, document_date: operationDate };
                await savePaperBlankCheck(scope, blank, evidence, attemptKey({ blank, evidence }), signal);
                setOptions(null); setPrefix(""); setCheckList(value => value + 1); setRegistry(false);
                setSelectedBlank(evidence.result === "confirmed" ? blankKey(blank) : none);
                changeDraft();
              })} />}
            </fieldset>}
          </div>}
        </>}
    </div>
    <details className="rounded-xl border border-line bg-surface p-4">
      <summary className="cursor-pointer font-semibold">Товары в накладной</summary>
      <ul className="mt-2 divide-y divide-line">
        {row.cargo.lines.map(line => {
          const label = identity.productLabels.get(line.line_no);
          const price = label?.gross_unit ?? label?.price;
          return <li key={JSON.stringify([line.line_no, line.warehouse])} className="grid gap-1 break-words py-2 sm:grid-cols-[1fr_auto]">
            <span>{label?.name ?? line.sku_code} <span className="text-sm text-muted">· {line.warehouse}</span></span>
            <span>{line.qty.replace(".", ",")} {label?.unit ?? ""}
              {price && <span className="text-sm text-muted"> · {price.replace(".", ",")} {label?.currency} за ед. {label?.gross_unit ? "с НДС" : "без НДС"}</span>}
            </span></li>;
        })}
      </ul>
    </details>
  </>;
}

function BlankCheck({ busy, onSave }: { busy: boolean; onSave: (
  blank: { series: string; number: string }, evidence: Parameters<typeof savePaperBlankCheck>[2],
) => void }) {
  const [result, setResult] = useState<Parameters<typeof savePaperBlankCheck>[2]["result"]>("confirmed");
  return <form className="space-y-3 rounded-lg border border-line p-3" onSubmit={event => {
    event.preventDefault();
    const form = new FormData(event.currentTarget);
    const value = (name: string) => String(form.get(name) ?? "").trim();
    onSave({ series: value("series").toUpperCase(), number: value("number") }, {
      owner_unp: value("owner") || null, source_reference: value("reference"), result,
    });
  }}>
    <div className="grid gap-2 sm:grid-cols-2">
      <label>Серия<input className={field} name="series" required maxLength={32} pattern="[A-Za-zА-Яа-яЁё0-9\\-]+" /></label>
      <label>Номер бланка<input className={field} name="number" required maxLength={32} inputMode="numeric" pattern="[0-9]+" /></label>
      <label>Ответ реестра<select className={field} value={result} onChange={event => setResult(event.target.value as typeof result)}>
        <option value="confirmed">Подтверждён</option><option value="wrong_owner">Другой владелец</option>
        <option value="invalid">Недействителен</option><option value="not_found">Бланк не найден</option>
      </select></label>
      <label>УНП владельца по реестру<input className={field} name="owner" inputMode="numeric" pattern="[0-9]{9}"
        maxLength={9} required={result === "confirmed" || result === "wrong_owner"} /></label>
    </div>
    <label className="block">Основание сверки<input className={field} name="reference" required maxLength={500}
      placeholder="Например, номер ответа реестра" /></label>
    <Button type="submit" disabled={busy}>Сохранить сверку</Button>
  </form>;
}
