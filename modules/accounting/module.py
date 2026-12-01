from __future__ import annotations

from functools import partial

from core.runtime.contract import ModuleContract, Reference, ReferenceColumn, Widget
from core.services import nbrb
from modules.accounting import (  # noqa: F401
    additional_expense_auto_post,
    bank_import,
    cost_review_schedule,
    expense_models,
    expense_routes,
    models,
    onec_cost_intake,
    routes,
    service,
    settlement_offsets,
    shipment_auto_post,
    shipment_return_posting,
)
from modules.accounting.gateway import AccountingService


async def on_posting_requested(payload, ctx):
    # Organization/source binding is supplied by a trusted module adapter, not a public webhook.
    org_id = payload.get("organization_id")
    if not isinstance(org_id, int) or isinstance(org_id, bool):
        raise service.AccountingError("Source event requires a resolved organization")
    routes.valid_month(payload["month"])
    await service.receive(ctx.session, org_id, payload["event_key"],
                          payload["month"], payload["posting"])


class AccountingModule(ModuleContract):
    name = "accounting"
    version = "0.1.0"
    api_prefix = "/accounting"

    def register(self, core):
        core.services.accounting = AccountingService(core.services)
        core.include_router(routes.router, prefix=self.api_prefix)
        core.include_router(shipment_return_posting.router, prefix=self.api_prefix)
        from modules.accounting.return_payout_approval import router as payout_router
        from modules.accounting.supplier_expense_payment_plans import router as payment_plan_router

        core.include_router(payout_router, prefix=self.api_prefix)
        core.include_router(payment_plan_router, prefix=self.api_prefix)
        core.include_router(expense_routes.router, prefix=self.api_prefix)
        # Document-driven stock issue belongs to accounting access. Reuse the
        # guarded shipment engine without granting access to the WMS package.
        from fastapi import APIRouter

        from modules.accounting.stock_issue_source import router as stock_issue_router
        from modules.wms.electronic_waybills import (
            check_electronic_waybill,
            submit_electronic_waybill,
        )
        from modules.wms.invoice_shipments import (
            cancel_paper_waybill,
            document_create_route,
            document_history_route,
            document_preview_route,
            document_read_route,
            document_reconcile_route,
            register_paper_waybill,
        )
        from modules.wms.paper_waybill_access import change_operator, read_operator
        from modules.wms.paper_waybill_blanks import read_blank_check, record_blank_check
        from modules.wms.paper_waybill_print_handoff import (
            change_print_handoff,
            read_print_handoff_options,
        )
        from modules.wms.paper_waybill_route_events import (
            add_route_event,
            list_route_events,
            print_route_event,
        )
        from modules.wms.waybill_workflow import (
            list_cargo_for_accounting,
            paper_cargo_blank_options,
            paper_cargo_preview,
        )
        core.include_router(stock_issue_router, prefix=self.api_prefix)
        shipment_router = APIRouter()
        operators = "/organizations/{org}/paper-waybill-operators/{operator_id}"
        shipment_router.add_api_route(operators, read_operator, methods=["GET"])
        shipment_router.add_api_route(operators, change_operator, methods=["PUT"])
        shipment_router.add_api_route("/organizations/{org}/paper-waybill-blank-checks", read_blank_check,
                                      methods=["GET"])
        shipment_router.add_api_route("/organizations/{org}/paper-waybill-blank-checks", record_blank_check,
                                      methods=["POST"], status_code=201)
        prefix = "/organizations/{org}/invoices/{document}/document-shipments"
        shipment_router.add_api_route(prefix + "/cargo", list_cargo_for_accounting, methods=["GET"])
        shipment_router.add_api_route(prefix + "/cargo/{key}/paper-blank-options", paper_cargo_blank_options,
                                      methods=["GET"])
        shipment_router.add_api_route(prefix + "/cargo/{key}/paper-preview", paper_cargo_preview, methods=["GET"])
        shipment_router.add_api_route(prefix + "/cargo/{key}/paper-preview", paper_cargo_preview, methods=["POST"])
        shipment_router.add_api_route(prefix + "/cargo/{key}/paper-print-handoff", read_print_handoff_options,
                                      methods=["GET"])
        shipment_router.add_api_route(prefix + "/cargo/{key}/paper-print-handoff", change_print_handoff, methods=["POST"])
        shipment_router.add_api_route(prefix + "/preview", document_preview_route, methods=["POST"])
        shipment_router.add_api_route(prefix + "/paper-waybill", register_paper_waybill,
                                      methods=["POST"], status_code=201)
        shipment_router.add_api_route(prefix + "/paper-waybill/{registration_id}/cancel", cancel_paper_waybill,
                                      methods=["POST"], status_code=201)
        route_evidence = prefix + "/paper-waybill/{registration_id}/route-events"
        shipment_router.add_api_route(route_evidence, add_route_event, methods=["POST"], status_code=201)
        shipment_router.add_api_route(route_evidence, list_route_events, methods=["GET"])
        shipment_router.add_api_route(route_evidence + "/{event_id}/print", print_route_event, methods=["GET"])
        shipment_router.add_api_route(prefix + "/electronic-waybill", submit_electronic_waybill,
                                      methods=["POST"], status_code=201)
        shipment_router.add_api_route(prefix + "/electronic-waybill/{submission_id}/check", check_electronic_waybill,
                                      methods=["POST"])
        shipment_router.add_api_route(prefix + "/reconcile", document_reconcile_route, methods=["POST"])
        shipment_router.add_api_route(prefix, document_create_route, methods=["POST"], status_code=201)
        shipment_router.add_api_route(prefix + "/by-key/{key}", document_read_route, methods=["GET"])
        shipment_router.add_api_route(prefix + "/history", document_history_route, methods=["POST"])
        core.include_router(shipment_router, prefix=self.api_prefix)
        core.subscribe("accounting.posting.requested", on_posting_requested)
        core.subscribe(additional_expense_auto_post.EVENT_TYPE, additional_expense_auto_post.on_ready)
        core.subscribe(additional_expense_auto_post.REGISTRATION_EVENT, additional_expense_auto_post.on_ready)
        core.subscribe(additional_expense_auto_post.POLICY_EVENT, additional_expense_auto_post.on_policy_changed)
        core.subscribe(additional_expense_auto_post.ACCOUNT_EVENT, additional_expense_auto_post.on_account_changed)
        core.subscribe(additional_expense_auto_post.CURRENCY_REFERENCE_EVENT,
                       additional_expense_auto_post.on_currency_reference_changed)
        core.outbox_recovery_organization_event_types.update((
            additional_expense_auto_post.REGISTRATION_EVENT,
            additional_expense_auto_post.POLICY_EVENT,
            additional_expense_auto_post.ACCOUNT_EVENT,
            shipment_auto_post.EVENT_TYPE,
            shipment_auto_post.ENTRY_EVENT,
        ))
        core.outbox_recovery_event_types.update(core.outbox_recovery_organization_event_types | {
            additional_expense_auto_post.CURRENCY_REFERENCE_EVENT,
            nbrb.QUOTE_AVAILABLE,
            shipment_auto_post.PACKAGE_EVENT,
            shipment_auto_post.RETRY_EVENT,
        })
        core.subscribe(nbrb.QUOTE_AVAILABLE, additional_expense_auto_post.on_quote_available)
        core.on_tick(additional_expense_auto_post.legacy_account_recovery_tick())
        core.on_tick(additional_expense_auto_post.registration_recovery_tick())
        core.subscribe(shipment_auto_post.EVENT_TYPE, shipment_auto_post.on_shipped)
        core.subscribe(shipment_auto_post.PACKAGE_EVENT, shipment_auto_post.on_dependency_available)
        core.subscribe(shipment_auto_post.ENTRY_EVENT, shipment_auto_post.on_dependency_available)
        core.subscribe(nbrb.QUOTE_AVAILABLE, shipment_auto_post.on_dependency_available)
        core.subscribe(shipment_auto_post.RETRY_EVENT, shipment_auto_post.on_retry)
        review_time = cost_review_schedule.configured_time(core.services.config.accounting_cost_review_time)
        if review_time is not None:
            core.on_tick(partial(cost_review_schedule.tick, scheduled_time=review_time))
        if core.services.config.accounting_onec_cost_intake:
            core.subscribe(onec_cost_intake.EVENT, onec_cost_intake.on_ready)
            core.outbox_recovery_event_types.add(onec_cost_intake.EVENT)
            core.outbox_recovery_organization_event_types.add(onec_cost_intake.EVENT)
            core.on_tick(partial(
                onec_cost_intake.tick, scheduled_time=review_time or cost_review_schedule.configured_time("02:00"),
            ))
        core.register_widget(Widget("accounting", "Бухгалтерия", source="accounting.entries"))
        core.register_reference(Reference(
            key="accounting.chart", title="План счетов Беларуси", department="Финансы",
            owner_schema="accounting", endpoint="/accounting/catalog/accounts",
            columns=(ReferenceColumn("code", "Счёт", editable=False),
                     ReferenceColumn("title", "Наименование", editable=False),
                     ReferenceColumn("parent", "Родительский счёт", editable=False),
                     ReferenceColumn("off_balance", "Забалансовый", "bool", editable=False),
                     ReferenceColumn("edition_status", "Редакция", editable=False)),
            permissions=("refs.view",), archivable=False, versioned=True, ai_exposed=False,
            description="Типовой справочник по постановлению № 50: базовая транскрипция доступного "
                        "официального текста через 2022 год. Применимая нормативная редакция требует "
                        "первичной сверки; рабочие счета ведутся по юрлицам.",
        ))


def get_module():
    return AccountingModule()
