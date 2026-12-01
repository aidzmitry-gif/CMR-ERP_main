"use client";

import { useEffect, useRef, useState } from "react";
import { useInstanceOrganization, withInstanceOrganization } from "@/components/instance-organization-gate";
import { Button } from "@/components/ui/button";
import { correctWarehousePackaging, issueWarehouseCargo, warehouseCargo, warehousePaperHandoff, WaybillAccessError, WaybillConnectionError,
  type CargoPackaging, type WarehouseCargo, type WarehouseCargoScope } from "@/lib/waybill-workflow-api";

const status: Record<WarehouseCargo["state"], string> = {
  needs_document: "Ожидает оформления накладной",
  awaiting_operator: "Ожидает квитанцию оператора",
  document_confirmed: "Накладная подтверждена",
  issued: "Товар выдан",
  blocked: "Выдача заблокирована по состоянию счёта",
};
const message = (error: unknown) => error instanceof Error ? error.message : "Не удалось проверить выдачу.";

export function WmsWaybillIssue({ scope }: { scope: WarehouseCargoScope }) {
  return <IssuePanel key={`${scope.organizationId}:${scope.documentId}:${scope.sourceKey}`} {...scope} />;
}

function IssuePanel({ organizationId, documentId, sourceKey }: WarehouseCargoScope) {
  const [row, setRow] = useState<WarehouseCargo | null>(null);
  const [busy, setBusy] = useState(true);
  const [error, setError] = useState("");
  const [issued, setIssued] = useState<number | null>(null);
  const [editing, setEditing] = useState(false);
  const [checkNeeded, setCheckNeeded] = useState(false);
  const [notice, setNotice] = useState("");
  const connection = useRef<AbortController | null>(null);
  const locked = useRef(false);
  const pendingCorrection = useRef<string | null>(null);

  useEffect(() => {
    const controller = new AbortController();
    connection.current = controller;
    void warehouseCargo({ organizationId, documentId, sourceKey }, controller.signal)
      .then(data => { if (!controller.signal.aborted) setRow(data); })
      .catch(cause => { if (!controller.signal.aborted) setError(message(cause)); })
      .finally(() => { if (!controller.signal.aborted) setBusy(false); });
    return () => controller.abort();
  }, [organizationId, documentId, sourceKey]);

  async function refresh(command?: { row: WarehouseCargo; correction?: { data: CargoPackaging; requestKey: string } }) {
    const signal = connection.current?.signal;
    if (!signal || signal.aborted || locked.current || (command && checkNeeded)) return;
    locked.current = true;
    setBusy(true);
    setError("");
    setNotice("");
    const scope = { organizationId, documentId, sourceKey };
    let changeError = "";
    try {
      if (command) {
        try {
          if (command.correction) {
            const { data, requestKey } = command.correction;
            pendingCorrection.current = requestKey;
            await correctWarehousePackaging(scope, command.row, data, requestKey, signal);
          } else {
            const act = await issueWarehouseCargo(scope, command.row, signal);
            if (!signal.aborted) setIssued(act);
          }
        } catch (cause) {
          if (cause instanceof WaybillAccessError) throw cause;
          changeError = message(cause);
        }
      }
      const latest = await warehouseCargo(scope, signal);
      if (!signal.aborted) {
        const context = latest.execution_context;
        const previous = row?.execution_context;
        const sameExecution = context.expected_principal === previous?.expected_principal
          && context.installation_revision === previous.installation_revision
          && context.installation_request_id === previous.installation_request_id
          && context.organization_unp === previous.organization_unp;
        const corrected = sameExecution && latest.request_key === pendingCorrection.current;
        setCheckNeeded(false);
        if (corrected) setNotice(latest.state === "needs_document"
          ? "Исправление сохранено. Для выдачи оформите накладную по новой редакции."
          : "Исправление сохранено.");
        if (!sameExecution || !latest.may_correct_packaging
            || latest.confirmation_id !== row?.confirmation_id || latest.digest !== row.digest) {
          setEditing(false);
          pendingCorrection.current = null;
        }
        setRow(latest);
        if (!corrected && (command?.correction || latest.state !== "issued")) setError(changeError);
      }
    } catch (cause) {
      if (!signal.aborted) {
        if (cause instanceof WaybillConnectionError && editing && row?.may_correct_packaging) {
          setCheckNeeded(true);
          setError("Не удалось проверить состояние груза. Введённые данные сохранены. Нажмите «Обновить статус».");
        } else {
          setEditing(false);
          setCheckNeeded(false);
          pendingCorrection.current = null;
          setRow(null);
          if (cause instanceof WaybillAccessError) setIssued(null);
          setError(cause instanceof WaybillAccessError ? message(cause) : changeError || message(cause));
        }
      }
    } finally {
      locked.current = false;
      if (!signal.aborted) setBusy(false);
    }
  }

  const act = issued ?? row?.act_id;
  return <section className="min-w-0 space-y-4 rounded-xl border border-line bg-surface p-4"
    aria-label="Выдача по накладной" aria-busy={busy}>
    <header>
      <h1 className="text-xl font-semibold">Груз и выдача товара</h1>
      <p className="text-sm text-muted">Счёт № {documentId}</p>
    </header>
    {busy && !row && !act && <p role="status">Загрузка груза…</p>}
    {error && <p role="alert">{error}</p>}
    {notice && <p role="status">{notice}</p>}
    {row && <div className="space-y-2 rounded-lg border border-line p-3">
      <p role="status" className="font-semibold">{checkNeeded ? "Статус груза нужно обновить" : act ? status.issued
        : row.cargo_block_reason ? "Груз нужно подготовить заново"
        : row.paper?.release_block_reason ? "Выдача по бланку заблокирована"
        : row.electronic?.release_block_reason ? "Выдача по ТТН‑1 заблокирована" : status[row.state]}</p>
      {row.cargo_block_reason && <p>{row.cargo_block_reason}</p>}
      <p>Груз № {row.confirmation_id} · редакция {row.revision} · {row.cargo.operation_date.split("-").reverse().join(".")}</p>
      <p>Мест {row.packaging.places} · масса брутто {row.packaging.gross_mass_kg.replace(".", ",")} кг</p>
      {row.waybill_reference && <p className="break-words">{row.waybill_reference}
        {row.paper?.release_block_reason && <> · {row.paper.release_block_reason}</>}
        {row.electronic?.release_block_reason && <> · {row.electronic.release_block_reason}</>}
      </p>}
      <ul className="space-y-1 break-words">
        {row.cargo.lines.map(line => <li key={JSON.stringify([line.line_no, line.warehouse])}>
          {line.sku_code} · {line.warehouse} · {line.qty.replace(".", ",")}
          {line.origin_slices && <details className="text-sm text-muted">
            <summary>Партии</summary>
            <ul>{line.origin_slices.map(slice => <li key={slice.receipt_line_id}>
              Строка поступления № {slice.receipt_line_id} · {slice.qty.replace(".", ",")}
            </li>)}</ul>
          </details>}
        </li>)}
      </ul>
      {!act && row.state === "document_confirmed" && !row.may_issue && <p>Для подтверждения требуется право отгрузки с выбранного склада.</p>}
    </div>}
    {act && <p>Внутренний акт WMS № {act}</p>}
    {row?.state === "needs_document" && !busy && !editing && !checkNeeded &&
      <WarehousePaperPrint organizationId={organizationId} documentId={documentId} sourceKey={sourceKey} />}
    {row?.may_correct_packaging && editing && !act && <PackagingEditor key={row.confirmation_id} row={row}
      busy={busy || checkNeeded} onCancel={() => setEditing(false)}
      onSave={(data, requestKey) => void refresh({ row, correction: { data, requestKey } })} />}
    <div className="flex flex-wrap gap-2">
      {row?.may_issue && !act && !editing && <Button disabled={busy} onClick={() => void refresh({ row })}>Подтвердить выдачу товара</Button>}
      {row?.may_correct_packaging && !act && !editing && <Button variant="secondary" disabled={busy}
        onClick={() => setEditing(true)}>Исправить массу и места</Button>}
      <Button variant="secondary" disabled={busy || editing && !checkNeeded} onClick={() => void refresh()}>Обновить статус</Button>
    </div>
  </section>;
}

function WarehousePaperPrint({ organizationId, documentId, sourceKey }: WarehouseCargoScope) {
  const [print, setPrint] = useState<Awaited<ReturnType<typeof warehousePaperHandoff>>>(null);
  const [error, setError] = useState("");
  useEffect(() => {
    const controller = new AbortController();
    void warehousePaperHandoff({ organizationId, documentId, sourceKey }, controller.signal)
      .then(result => { if (!controller.signal.aborted) setPrint(result); })
      .catch(cause => { if (!controller.signal.aborted) setError(message(cause)); });
    return () => controller.abort();
  }, [organizationId, documentId, sourceKey]);
  if (error) return <p role="status">{error}</p>;
  if (!print) return null;
  return <div className="space-y-2 rounded-lg border border-line p-3">
    <p className="font-semibold">Накладная передана вам на печать</p>
    <p>{print.kind === "tn" ? "ТН‑2" : "ТТН‑1"} {print.series} {print.number} · {print.layout === "appendix" ? "с приложением" : "без приложения"}</p>
    <a className="inline-flex min-h-10 items-center text-accent underline" href={print.href}
      target="_blank" rel="noreferrer">Открыть печатную форму</a>
  </div>;
}

function PackagingEditor({ row, busy, onCancel, onSave }: {
  row: WarehouseCargo; busy: boolean; onCancel: () => void; onSave: (data: CargoPackaging, requestKey: string) => void;
}) {
  const [places, setPlaces] = useState(String(row.packaging.places));
  const [mass, setMass] = useState(row.packaging.gross_mass_kg.replace(".", ","));
  const [reason, setReason] = useState("");
  const attempt = useRef<{ payload: string; requestKey: string } | null>(null);
  const massValue = mass.trim().replace(",", ".");
  const placesValue = Number(places);
  const valid = /^\d+$/.test(places) && placesValue > 0 && placesValue <= 1_000_000
    && /^\d{1,11}(\.\d{1,3})?$/.test(massValue) && Number(massValue) > 0 && reason.trim().length > 0
    && (placesValue !== row.packaging.places || Number(massValue) !== Number(row.packaging.gross_mass_kg));
  const input = "block w-full min-w-0 rounded border border-line bg-surface p-2";
  return <form className="space-y-3 rounded-lg border border-line p-3" onSubmit={event => {
    event.preventDefault();
    if (!valid || busy) return;
    const data = { places: placesValue, gross_mass_kg: Number(massValue).toFixed(3), correction_reason: reason.trim() };
    const payload = JSON.stringify(data);
    if (attempt.current?.payload !== payload) {
      attempt.current = { payload, requestKey: crypto.randomUUID() };
    }
    onSave(data, attempt.current.requestKey);
  }}>
    <fieldset disabled={busy} className="space-y-3">
      <legend className="font-semibold">Исправить массу и места</legend>
      {row.state !== "needs_document" && <p>После сохранения потребуется накладная по новой редакции груза.</p>}
      <div className="grid gap-2 sm:grid-cols-2">
        <label>Число мест <input className={input} required inputMode="numeric" value={places}
          onChange={event => setPlaces(event.target.value)} /></label>
        <label>Масса брутто, кг <input className={input} required inputMode="decimal" value={mass}
          onChange={event => setMass(event.target.value)} /></label>
      </div>
      <label className="block">Причина исправления <textarea className={input} required maxLength={1000}
        value={reason} onChange={event => setReason(event.target.value)} /></label>
      <div className="flex flex-wrap gap-2">
        <Button type="submit" disabled={!valid}>Сохранить исправление</Button>
        <Button type="button" variant="secondary" onClick={onCancel}>Отмена</Button>
      </div>
    </fieldset>
  </form>;
}

export const WmsWaybillIssueForInstallation = withInstanceOrganization(
  function WmsWaybillIssueForInstallation({ documentId, sourceKey }: { documentId: number; sourceKey: string }) {
    return <WmsWaybillIssue scope={{ organizationId: useInstanceOrganization().id, documentId, sourceKey }} />;
  },
);
