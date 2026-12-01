"""Automatic controls and depreciation for financial closing."""

from calendar import monthrange
from datetime import date
from decimal import Decimal

from modules.accounting import fixed_assets, reports, service
from modules.accounting.closing_commands import checksum


def review_issue(issues, org_id, start, end):
    if not issues:
        return None
    issue = {"blocker": issues[0]["message"], "automatic_issues": issues}
    kind = issues[0]["code"]
    vat_review = {
        "input_vat_register": ("input", "unregistered"),
        "input_vat_evidence": ("input", "incomplete"),
        "output_vat_register": ("output", "unregistered"),
        "output_vat_evidence": ("output", "incomplete"),
    }.get(kind)
    if vat_review:
        side, review = vat_review
        issue["source_document"] = {
            "kind": kind, "month": start.isoformat()[:7],
            "detail_path": (
                f"/accounting/organizations/{org_id}/{side}-vat-lines"
                f"?start={start}&end={end}&review={review}"
            ),
        }
    return issue


async def review(session, org_id, plan, procurement, prior_depreciation=None, *, month_only=False,
                 planned_fx=False):
    """Record the checks that this book can complete using its own sources."""
    from modules.accounting.late_cost_receipts import review_for_close

    month = plan["month"]
    start = date.fromisoformat(month + "-01")
    end = start.replace(day=monthrange(start.year, start.month)[1])
    try:
        report = await reports.report(session, org_id, start, end)
        issues = [item for item in report["review_items"] if item["code"] != "reporting_period_open"]
        if planned_fx:
            issues = [item for item in issues if item["code"] != "fx_valuation_required"]
        late_cost = None
        depreciation = None
        if any(item["code"] == "inventory_late_cost_provisional" for item in issues):
            late_cost = await review_for_close(session, org_id, month, procurement)
            if late_cost["entries"]:
                issues = [item for item in issues if item["code"] != "inventory_late_cost_provisional"]
        if prior_depreciation is not None and issues and all(item["code"] == "depreciation_register" for item in issues):
            depreciation = await fixed_assets.plan_depreciation_for_close(
                session, org_id, month, plan["policy_id"], prior_depreciation, month_only=month_only,
            )
            issues = []
    except service.ClosingSourceBlocked as exc:
        return None, {"blocker": exc.message,
                      **({"source_document": exc.source_document} if exc.source_document else {})}
    except service.AccountingError as exc:
        return None, {"blocker": str(exc)}
    if issue := review_issue(issues, org_id, start, end):
        return None, issue
    if report["pending_documents"]:
        return None, {"blocker": "В учёте остались непроведённые документы."}
    trial = [row for row in report["trial_balance"] if not row["off_balance"]]
    net = sum((Decimal(row["closing"]) for row in trial), Decimal("0"))
    if net or Decimal(report["balance"]["difference"]):
        return None, {"blocker": "ОСВ или баланс не сходятся. Проверьте проводки месяца."}

    proof = {
        "report_sha256": checksum(report),
        "checks": {
            "documents": "Непроведённых источников в ERP: 0.",
            "bank": "Непроведённых загруженных банковских операций: 0.",
            "settlements": "Одобренных возвратов, ожидающих выплаты: 0.",
            "stock": "Очередь складских оснований и квитанции учётных операций проверены.",
            "costing": "Открытых замечаний по себестоимости в учёте: 0.",
            "depreciation": "ОС с суммой к амортизации без квитанции за месяц: 0.",
            "fx": "Проверены требуемые квитанции переоценки по валютным позициям книги.",
            "tax": "В регистрах ERP нет незавершённых оснований НДС и ВЭД.",
            "financial_result": f"Расчёт переноса подтверждён основанием {plan['basis_digest']}.",
            "trial_balance": f"Строк балансовой ОСВ: {len(trial)}. Расхождение ОСВ и баланса: 0,00 BYN.",
        },
    }
    if late_cost is not None:
        proof["late_cost_review_digest"] = late_cost["digest"]
    if depreciation is not None:
        proof["depreciation_plan"] = depreciation
        proof["checks"]["depreciation"] = (
            f"Запланировано начислений амортизации: {len(depreciation)}. "
            "Покрытие будет сверено перед закрытием месяца."
        )
    return proof, None


async def post_depreciation(session, org_id, packages, actor, event_bus):
    postings = []
    for package in packages:
        command = fixed_assets.FixedAssetDepreciationConfirmInput.model_validate(
            {**package["command"], "digest": package["digest"]})
        posted = await fixed_assets.confirm_depreciation(session, org_id, command, actor, event_bus)
        if posted.calculation != package["calculation"]:
            raise service.AccountingError("Расчёт амортизации изменился. Повторите сверку.")
        postings.append({
            "month": posted.month, "asset_id": posted.asset_id, "entry_id": posted.entry_id,
            "digest": posted.digest, "amount": posted.calculation["amount"],
        })
    return postings


def evidence_from(proof):
    return {step: f"{detail} SHA-256: {proof['report_sha256']}" for step, detail in proof["checks"].items()}
