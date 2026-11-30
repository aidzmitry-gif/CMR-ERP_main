"""Prefill a statutory shipment-document review from a verified WMS act.

The result is deliberately a read-only draft.  A warehouse act is evidence of
physical movement, but it is not a Belarusian TN/TTN and this module does not
invent sender, recipient, vehicle, prices, VAT treatment or signatures.
"""

import hashlib
import json
from decimal import Decimal, InvalidOperation
from typing import Literal

from core.services.sku_master import unit_physical_profile
from modules.accounting import service

DocumentKind = Literal["tn", "ttn"]

_COMMON_REQUIRED = (
    "sender_legal_entity",
    "recipient_legal_entity",
    "contract_reference",
    "document_number",
    "document_date",
    "operation_date",
    "items.unit_and_price",
    "items.vat_basis",
)
_TTN_REQUIRED = (
    "carrier",
    "vehicle_registration",
    "driver",
    "route",
    "loading_point",
    "unloading_point",
)
_SCENARIO_TEXT_FIELDS = (
    "form_version",
    "numbering_rule",
    "signing_rule",
    "exchange_rule",
    "evidence",
)


def _digest(value: object) -> str:
    return hashlib.sha256(
        json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def _quantity(lines: list[dict]) -> str:
    total = Decimal("0")
    try:
        for line in lines:
            total += Decimal(str(line["qty"]))
    except (KeyError, InvalidOperation, TypeError) as exc:
        raise service.AccountingError("Physical shipment quantity is invalid") from exc
    return format(total, ".6f").rstrip("0").rstrip(".") or "0"


def _shipment_policy(policy: object | None, kind: DocumentKind | None, operation_date: object) -> dict:
    """Expose only an explicit, date-selected policy scenario for review.

    A configured scenario is intentionally *not* a statutory issue approval:
    electronic signing and external exchange remain outside this local module.
    """
    result = {
        "status": "missing_accounting_policy",
        "policy_id": None,
        "effective_from": None,
        "normative_verified": None,
        "operation_date": str(operation_date),
        "scenario": None,
    }
    if policy is None:
        return result

    result.update({
        "policy_id": getattr(policy, "id", None),
        "effective_from": str(getattr(policy, "effective_from", "")) or None,
        "normative_verified": bool(getattr(policy, "normative_verified", False)),
    })
    if kind is None:
        result["status"] = "document_kind_not_selected"
        return result
    configured = getattr(policy, "shipment_documents", None)
    if not isinstance(configured, dict):
        result["status"] = "missing_shipment_document_policy"
        return result
    scenarios = configured.get("scenarios")
    if not isinstance(scenarios, list):
        result["status"] = "invalid_shipment_document_policy"
        return result
    scenario = next((item for item in scenarios if isinstance(item, dict) and item.get("kind") == kind), None)
    if scenario is None:
        result["status"] = "document_kind_not_configured"
        return result
    if (scenario.get("exchange_mode") not in {"paper", "electronic"}
            or any(not isinstance(scenario.get(field), str) or not scenario[field].strip()
                   or "\x00" in scenario[field] for field in _SCENARIO_TEXT_FIELDS)):
        result["status"] = "invalid_shipment_document_policy"
        return result
    result["scenario"] = {field: scenario[field] for field in ("kind", "exchange_mode", *_SCENARIO_TEXT_FIELDS)}
    result["status"] = "review_ready" if result["normative_verified"] else "normative_basis_unverified"
    return result


def _policy_blocker(status: str) -> str | None:
    messages = {
        "missing_accounting_policy": "На дату операции нет применимой версии учётной политики.",
        "document_kind_not_selected": "Выберите вид ТН или ТТН; вид документа не определяется по акту WMS.",
        "missing_shipment_document_policy": "В версии учётной политики нет настроенного сценария ТН/ТТН.",
        "document_kind_not_configured": "Для выбранного вида документа в учётной политике нет отдельного сценария.",
        "invalid_shipment_document_policy": "Настройка ТН/ТТН в учётной политике неполная или повреждена.",
        "normative_basis_unverified": "Нормативная база выбранной версии учётной политики не подтверждена бухгалтером.",
    }
    return messages.get(status)


def _mass(quantity, unit_mass):
    if unit_mass is None:
        return None
    if type(unit_mass) is not int or unit_mass <= 0:
        raise service.AccountingError("Shipment mass source is invalid")
    total = Decimal(quantity) * unit_mass
    if not total.is_finite() or total <= 0 or total != total.to_integral_value():
        return None
    return int(total) if total <= 2**53 - 1 else None


def _item_batches(batches, line, profile):
    result = []
    for batch in batches:
        metadata = batch["metadata"] or {}
        if batch.get("unit") is not None and batch["unit"] != line["unit"]:
            raise service.AccountingError("Shipment batch unit differs from the issued invoice")
        measured = "measured_packed_unit_mass_g" in metadata
        packed = metadata.get("measured_packed_unit_mass_g", profile.get("packed_mass_g"))
        net = profile.get("net_mass_g")
        if type(packed) is int and net is not None and packed < net:
            raise service.AccountingError("Shipment packed mass is lower than its net mass")
        item = {
            **{field: batch[field] for field in ("source_movement_id", "receipt_line_id", "qty", "lot", "primary_source_line")},
            "country_of_origin": metadata.get("country_of_origin"),
            "is_imported": metadata.get("is_imported"),
            "import_document_reference": metadata.get("import_document_reference"),
            "tnved_code": metadata.get("tnved_code") or line.get("tnved_code"),
            "packed_unit_mass_g": packed,
            "packed_mass_total_g": _mass(batch["qty"], packed),
            "packed_mass_source": None if packed is None else "purchase_batch" if measured else "issued_invoice",
        }
        if "measured_packed_unit_volume_mm3" in metadata:
            volume = metadata["measured_packed_unit_volume_mm3"]
            # Preserve exact values above the browser's safe integer range.
            item["measured_packed_unit_volume_mm3"] = None if volume is None else str(volume)
        if "actual_batch_duty" in metadata:
            # The receipt records duty for the whole batch. It is not a shipment charge.
            duty = metadata["actual_batch_duty"]
            item["actual_batch_duty"] = None if duty is None else dict(duty)
        return_origin = batch.get("customer_return_origin")
        if return_origin is not None:
            expected = {
                "admission_id", "quality_line_id", "accounting_receipt_id", "accounting_line_id",
                "original_lot", "restored_cost_byn", "unit",
            }
            if not isinstance(return_origin, dict):
                raise service.AccountingError("Shipment customer return lineage is invalid")
            try:
                restored_cost = Decimal(str(return_origin.get("restored_cost_byn")))
            except (TypeError, ValueError, ArithmeticError) as exc:
                raise service.AccountingError("Shipment customer return cost evidence is invalid") from exc
            if (set(return_origin) != expected
                    or any(type(return_origin.get(key)) is not int or return_origin[key] <= 0
                           for key in ("admission_id", "quality_line_id", "accounting_receipt_id", "accounting_line_id"))
                    or not isinstance(return_origin.get("original_lot"), str) or not return_origin["original_lot"].strip()
                    or not isinstance(return_origin.get("unit"), str) or not return_origin["unit"].strip()
                    or not isinstance(return_origin.get("restored_cost_byn"), str)
                    or not restored_cost.is_finite() or restored_cost <= 0):
                raise service.AccountingError("Shipment customer return lineage is invalid")
            if return_origin["unit"] != line["unit"]:
                raise service.AccountingError("Customer return origin unit differs from issued invoice")
            item["customer_return_origin"] = dict(return_origin)
        result.append(item)
    return result


def _product_fields(line: dict, quantity: str, batches: list) -> dict:
    if not line:
        return {}
    gross = line.get("gross_unit")
    net = line.get("price")
    _, physical = unit_physical_profile({"unit_physical": line.get("unit_physical")}, line["unit"])
    profile = physical or {}
    batch_facts = _item_batches(batches, line, profile)
    masses = [batch["packed_mass_total_g"] for batch in batch_facts]
    packed_total = _mass(quantity, profile.get("packed_mass_g"))
    if masses:
        packed_total = sum(masses) if all(mass is not None for mass in masses) else None
        if packed_total is not None and packed_total > 2**53 - 1:
            packed_total = None
    qty = Decimal(quantity)
    per_pack = profile.get("units_per_package")
    packages = (int(qty) + per_pack - 1) // per_pack if per_pack and qty == qty.to_integral_value() else None
    return {
        "name": line.get("name"),
        "unit": line.get("unit"),
        "unit_price": gross if gross is not None else net,
        "unit_price_basis": "gross" if gross is not None else "net" if net is not None else None,
        "currency": line.get("currency"),
        "vat_rate": line.get("vat_rate"),
        "vat_basis": line.get("vat_basis"),
        "tnved_code": line.get("tnved_code"),
        "net_mass_total_g": _mass(quantity, profile.get("net_mass_g")),
        "packed_mass_total_g": packed_total,
        "estimated_packages": packages,
        "batches": batch_facts,
    }


def build(receipt: dict, kind: DocumentKind | None = None, policy: object | None = None) -> dict:
    """Return a stable, source-bound TN/TTN preparation package."""
    if not isinstance(receipt, dict) or not isinstance(receipt.get("snapshot"), dict):
        raise service.AccountingError("Verified physical shipment source is required")
    snapshot = receipt["snapshot"]
    lines = snapshot.get("lines")
    if not isinstance(lines, list) or not lines:
        raise service.AccountingError("Physical shipment has no verified lines")
    selected = kind if kind in {"tn", "ttn"} else None
    label = {"tn": "ТН", "ttn": "ТТН"}.get(selected) if selected else None
    required = list(_COMMON_REQUIRED) + (list(_TTN_REQUIRED) if selected == "ttn" else [])
    source_recipient = receipt.get("source_recipient")
    contract_basis = receipt.get("source_contract_basis") or {}
    contract_identity = None
    if contract_basis.get("status") == "verified":
        contract_identity = {"reference": "sales.deal_document", "source": "sales",
                             "id": contract_basis["contract_id"], "number": contract_basis["contract_number"],
                             "version": contract_basis["contract_version"], "title": "Договор продажи"}
    invoice_lines = receipt.get("source_invoice_lines", {})
    source_batches = receipt.get("source_batches", {})
    prefilled = {
        "source_key": receipt.get("source_key"),
        "source_digest": receipt.get("digest"),
        "act_id": receipt.get("act_id"),
        "organization_id": snapshot.get("organization_id"),
        "sales_document_id": snapshot.get("document_id"),
        "sales_document_version": snapshot.get("document_version"),
        "recipient_identity": source_recipient,
        "contract_identity": contract_identity,
        "commercial": receipt.get("source_commercial"),
        "operation_date": snapshot.get("operation_date"),
        "items": [
            {
                "line_no": row.get("line_no"),
                "sku_code": row.get("sku_code"),
                "warehouse": row.get("warehouse"),
                "quantity": row.get("qty"),
                "source": row.get("source"),
                **_product_fields(invoice_lines.get(row.get("line_no"), {}), row["qty"],
                                  source_batches.get(row["source"], [])),
            }
            for row in lines
        ],
        "total_quantity": _quantity(lines),
    }
    shipment_policy = _shipment_policy(policy, selected, snapshot.get("operation_date"))
    blockers = [
        "Внутренний акт WMS не является ТН или ТТН.",
        "Черновик не содержит подписи, ЭЦП или подтверждения внешнего оператора.",
        "Заполните обязательные реквизиты и подтвердите форму бухгалтером.",
        "Выпуск ТН/ТТН из этого черновика недоступен до отдельного подключённого контура.",
    ]
    if not isinstance(source_recipient, dict):
        blockers.append("Покупатель не подтверждён неизменяемым снимком исходного счёта.")
    elif source_recipient.get("directory_current") is not True:
        blockers.append("Покупатель исходного счёта больше не активен в справочнике; новая редакция заблокирована, история остаётся доступной.")
    policy_blocker = _policy_blocker(shipment_policy["status"])
    if policy_blocker is not None:
        blockers.insert(1, policy_blocker)
    package = {
        "status": "draft_required",
        "document_kind": selected,
        "document_label": label,
        "options": [
            {"kind": "tn", "label": "ТН"},
            {"kind": "ttn", "label": "ТТН"},
        ],
        "source": {
            "kind": "verified_internal_physical_shipment",
            "source_key": receipt.get("source_key"),
            "digest": receipt.get("digest"),
            "act_id": receipt.get("act_id"),
        },
        "shipment_document_policy": shipment_policy,
        "prefilled": prefilled,
        "required_fields": required,
        "blockers": blockers,
        "can_issue": False,
        "statutory_certified": False,
    }
    package["draft_digest"] = _digest(package)
    return package
