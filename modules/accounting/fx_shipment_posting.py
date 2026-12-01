"""Preflight the complete accounting effect of a verified foreign shipment."""

from datetime import date
from decimal import Decimal

from sqlalchemy import text

from modules.accounting import (
    automatic_shipments,
    fx_revaluation,
    fx_shipment_journal,
    fx_shipment_valuation,
    service,
    shipment_auto_post,
    shipment_source_cost,
)
from modules.accounting.schemas import CurrencyRevaluationPolicyInput, PostingInput
from modules.accounting.shipment_source_valuation import _text, _units


def buyer_dimensions(transaction):
    buyer = {
        "counterparty": transaction["buyer_name"], "counterparty_id": str(transaction["buyer_id"]),
        "contract": transaction["contract_number"], "contract_id": str(transaction["contract_id"]),
        "contract_version": str(transaction["contract_version"]), "contract_source": "sales",
        "contract_title": "Договор продажи",
    }
    if transaction.get("buyer_unp"):
        buyer["counterparty_unp"] = transaction["buyer_unp"]
    return buyer


def _draft_lines(value, cost, sales, advance_account):
    buyer = buyer_dimensions(value["transaction_basis"])
    invoice = value["invoice_id"]
    foreign = value["currency"]
    lines = []

    for row in value["lines"]:
        number = row["line_no"]
        audit = {"line_no": number}
        vat = {"vat_rate": row["vat_rate"], "vat_basis": "Выпущенный счёт"}
        if _units(row["advance_applied"]):
            lines.append(dict(
                role="customer_advance", side="debit", account=advance_account,
                currency=foreign, original_amount=row["advance_applied"], amount_byn=row["advance_applied_byn"],
                dimensions={**buyer, "settlement_document": f"{service.FOREIGN_CUSTOMER_ADVANCE_PREFIX}{invoice}"},
                **audit,
            ))
        if _units(row["debt"]):
            quote = value["shipment_rate"]
            rounded = fx_revaluation._converted(Decimal(row["debt"]), Decimal(quote["official_rate"]), quote["scale"])
            lines.append(dict(
                role="receivable", side="debit", account=sales.buyer_account,
                currency=foreign, original_amount=row["debt"], amount_byn=row["debt_byn"],
                official_conversion_byn=format(rounded, ".2f"),
                conversion_carry_byn=_text(_units(row["debt_byn"]) - _units(format(rounded, ".2f"))),
                dimensions={**buyer, "settlement_document": f"sales:document:{invoice}"}, **audit,
            ))
        if _units(row["gross_byn"]) or _units(row["advance_applied"]):
            lines.append(dict(role="sales_revenue", side="credit", account=sales.revenue_account,
                              currency="BYN", amount_byn=row["gross_byn"], dimensions=vat, **audit))
        if _units(row["vat_byn"]):
            lines.extend([
                dict(role="vat_on_revenue", side="debit", account=sales.vat_revenue_account,
                     currency="BYN", amount_byn=row["vat_byn"], dimensions=vat, **audit),
                dict(role="vat_payable", side="credit", account=sales.vat_payable_account,
                     currency="BYN", amount_byn=row["vat_byn"], dimensions=vat, **audit),
            ])
    for lot in cost["lots"]:
        lines.extend([
            dict(role="cost_of_sales", side="debit", account=sales.expense_account,
                 currency="BYN", amount_byn=lot["cost_byn"], dimensions={}, cost_basis_digest=lot["basis_digest"]),
            dict(role="inventory_issue", side="credit", account=lot["account"],
                 currency="BYN", amount_byn=lot["cost_byn"], quantity=lot["quantity"],
                 dimensions=lot["inventory_dimensions"],
                 cost_basis_digest=lot["basis_digest"]),
        ])
    return lines


async def prepare(session, org_id, receipt, services, *, explain_blocks=True):
    try:
        value = await fx_shipment_valuation.prepare(session, org_id, receipt, services, require_posted=True)
    except shipment_auto_post.ShipmentHeld as exc:
        if not explain_blocks:
            raise
        raise service.AccountingError(
            f"Сначала отразите предыдущую отгрузку по этому счёту № {exc.links['predecessor_act_id']}"
        ) from exc
    on = date.fromisoformat(value["operation_date"])
    policy, sales = await automatic_shipments.effective_settings(session, org_id, on)
    fx = CurrencyRevaluationPolicyInput.model_validate(policy.currency_revaluation)
    if policy.id != value["policy_id"] or sales.buyer_account not in fx.monetary_accounts:
        raise service.AccountingError("Счёт долга покупателя должен входить в валютную учётную политику")
    wms = services.wms_reservations
    facts = await wms.accounting_shipment_valuation_facts(session, org_id, receipt)
    try:
        await shipment_auto_post.require_lot_predecessors_posted(session, org_id, receipt, facts["allocations"], wms)
    except shipment_auto_post.ShipmentHeld as exc:
        if not explain_blocks:
            raise
        raise service.AccountingError(
            f"Сначала отразите предыдущую отгрузку партии № {exc.links['predecessor_act_id']}"
        ) from exc
    try:
        cost = await shipment_source_cost.calculate(
            session, org_id, receipt, facts["allocations"], getattr(services, "procurement_source", None),
            include_valuation=True,
        )
    except shipment_source_cost.CostBasisBlocked as exc:
        if not explain_blocks:
            raise
        message = "Сверьте учётную стоимость партии по документу поступления"
        if exc.receipt_id is not None:
            message = f"Сначала проведите документ поступления № {exc.receipt_id}"
        raise service.AccountingError(message) from exc
    if cost["status"] != "verified" or cost["policy_id"] != policy.id or not cost["lots"]:
        raise service.AccountingError("Повторите расчёт после сверки партий и учётной политики")

    lines = _draft_lines(value, cost, sales, fx.customer_advance_account)
    accounts = await service.accounts_on(session, org_id, on)
    for line in lines:
        account = accounts.get(line["account"])
        if account is None or set(account.required_dimensions) - line["dimensions"].keys():
            raise service.AccountingError(f"Сверьте аналитику счёта {line['account']}")
        if line["currency"] != "BYN" and not account.currency_tracking:
            raise service.AccountingError(f"Счёт {line['account']} должен поддерживать валютный учёт")
    net = _units(value["totals"]["net_byn"])
    basis = {
        "valuation": value, "inventory_cost": cost, "draft_lines": lines,
        "totals": {
            "net_revenue_byn": _text(net), "cost_of_sales_byn": cost["total_byn"],
            "gross_profit_byn": _text(net - _units(cost["total_byn"])),
        },
    }
    source = f"wms:physical-shipment:{org_id}:{receipt['source_key']}"
    review_digest = fx_revaluation._digest(basis)
    basis["journal_pages"] = fx_shipment_journal.compile_pages(basis, source, review_digest)
    turnovers = {"debit": 0, "credit": 0}
    for page in basis["journal_pages"]:
        for line in page["posting"]["lines"]:
            turnovers[line["side"]] += _units(format(Decimal(line["amount"]), ".2f"))
    basis["totals"].update(debit_byn=_text(turnovers["debit"]), credit_byn=_text(turnovers["credit"]))
    available = session.bind.dialect.name == "postgresql"
    needs_rounding = any(
        "carry_kind" in fact for page in basis["journal_pages"] for fact in page["foreign_line_basis"]
    ) or any(
        Decimal(line["amount"]) == 0 for page in basis["journal_pages"] for line in page["posting"]["lines"]
    )
    if available and needs_rounding:
        available = await session.scalar(text(
            "SELECT to_regprocedure('accounting.fx_shipment_expected_legs(jsonb)') IS NOT NULL"
        ))
    if available:
        for page in basis["journal_pages"]:
            await service.validate_posting(
                session, org_id, PostingInput(**page["posting"]), inventory_sale=True, foreign_shipment=True,
            )
    return {**basis, "basis_digest": fx_revaluation._digest(basis),
            "posted": False, "confirmation_available": available}
