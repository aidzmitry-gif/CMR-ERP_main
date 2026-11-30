"""Модуль Integrations — реализация ModuleContract."""
from __future__ import annotations

import os

from core.runtime.contract import ModuleContract, Permission
from core.runtime.core import Core
from modules.integrations import routes
from modules.integrations.alfa import AlfaBankClient
from modules.integrations.client import OneCClient
from modules.integrations.registry import RegistryClient
from modules.integrations.stock import StockService
from modules.integrations.sync_tick import tick_sync_out
from modules.integrations.telephony import ZruchnaClient


class IntegrationsModule(ModuleContract):
    name = "integrations"
    version = "0.1.0"
    api_prefix = "/integrations"

    def register(self, core: Core) -> None:
        core.include_router(routes.router, prefix=self.api_prefix)
        core.declare_permissions([
            Permission("integrations.sync", "Синхронизация с 1С"),
            Permission("integrations.telephony", "Инициация звонков (click-to-call)"),
        ])
        # опубликовать 1С-коннектор и складской шлюз в фасаде ядра — другие модули
        # пишут/читают в 1С и резервируют остатки через core.services, не импортируя
        # этот модуль (§2.4).
        cfg = core.config
        core.services.onec = OneCClient(
            cfg.onec_base_url,
            getattr(cfg, "onec_user", "") or "",
            getattr(cfg, "onec_password", "") or "",
            allow_demo=getattr(cfg, "environment", "prod").lower() in {"dev", "development", "test"},
            expense_mapping_file=os.getenv("AIOS_ONEC_EXPENSE_MAPPING_FILE", ""),
        )
        # Цена/себес для маржи/КП: только когда 1С сконфигурирована (иначе dev-mock/демо).
        if cfg.onec_base_url:
            from modules.integrations.price_cost import StockPriceCostSource

            core.services.price_cost = StockPriceCostSource()
        core.services.stock = (
            StockService(source=core.services.onec) if core.services.onec.stock_source_available else None
        )
        core.services.registry = RegistryClient(
            cfg.egr_base_url,
            allow_demo=getattr(cfg, "environment", "prod").lower() in {"dev", "development", "test"},
        )
        # телефонный шлюз: исходящий звонок через облачную АТС zruchna. Входящие
        # события идут не через шлюз, а webhook'ом → шина (см. routes/telephony).
        core.services.telephony = ZruchnaClient(core.config.telephony_originate_url)
        # банковский шлюз (Альфа host-to-host): входящие зачисления клиентов → авто-проводка
        # оплат в finance. Пустые креды → пусто (честная деградация, не выдумываем оплаты).
        core.services.bank = AlfaBankClient(
            getattr(cfg, "alfa_base_url", "") or "",
            getattr(cfg, "alfa_token", "") or "",
            getattr(cfg, "alfa_account", "") or "",
        )
        # M3: фоновый шаг исходящей выгрузки ERP → 1С (очередь sync_link → post_document)
        core.on_tick(tick_sync_out)


def get_module() -> ModuleContract:
    return IntegrationsModule()
