"""Register reviewed account versions for the verified historical 1C journal."""

import re
from collections import Counter
from typing import Annotated

from pydantic import Field, StringConstraints
from sqlalchemy import func, select, text

from modules.accounting import onec_ledger_intake, service
from modules.accounting.closing_commands import checksum
from modules.accounting.models import Account, Audit, Entry
from modules.accounting.schemas import ACCOUNT_CODE_PATTERN, AccountInput

ACTION = "onec_historical_chart_registered"


class HistoricalAccountVersion(AccountInput):
    source_ref: str = Field(min_length=1, max_length=80)
    code: Annotated[str, StringConstraints(strip_whitespace=False, min_length=1, max_length=32)]
    currency_tracking: bool = Field(strict=True)
    quantity_tracking: bool = Field(strict=True)
    cash: bool = Field(strict=True)


async def register(session, org_id, payload, source_digest, reviewed_chart):
    if session.get_bind().dialect.name != "postgresql":
        raise service.AccountingError("Исторический план счетов требует PostgreSQL.")
    org = await service.lock_organization(session, org_id)
    payload, cutover, through, _ = onec_ledger_intake.verified_payload(payload, source_digest, org.unp)
    if reviewed_chart["source_digest"] != source_digest:
        raise service.AccountingError("План счетов проверен для другого пакета 1С.")
    versions = [HistoricalAccountVersion.model_validate(data) for data in reviewed_chart["accounts"]]
    if (not versions or len({version.source_ref for version in versions}) != len(versions)
            or len({version.code for version in versions}) != len(versions)):
        raise service.AccountingError("Исторические счета должны иметь однозначные коды и ссылки 1С.")
    source = payload["book"]["source"]
    used = {side["accountRef"] for row in source["ledger"] for side in row["sides"].values() if side}
    code_occurrences = Counter(source["accountMetaByRef"][ref]["Code"] for ref in used)
    for version in versions:
        source_account = source["accountMetaByRef"].get(version.source_ref)
        if re.fullmatch(ACCOUNT_CODE_PATTERN, version.code.strip()):
            raise service.AccountingError("Цифровые счета создаются штатным оператором плана счетов.")
        if (version.source_ref not in used or not source_account or source_account["Code"] != version.code
                or code_occurrences[version.code] != 1
                or not version.code.strip() or not version.code.isprintable()
                or version.valid_from > cutover
                or "required_dimensions" not in version.model_fields_set
                or source_account["OffBalance"] != (version.category == "off_balance")):
            raise service.AccountingError("Версия исторического счёта отличается от проверенного источника 1С.")
        if any(source_key in source_account and source_account[source_key] is not getattr(version, field)
               for source_key, field in (("Валютный", "currency_tracking"), ("Количественный", "quantity_tracking"))):
            raise service.AccountingError("Валютный или количественный учёт отличается от исходного счёта 1С.")

    latest = await session.scalar(select(func.max(Entry.posting_date)).where(Entry.organization_id == org_id))
    admitted, created = [], []
    for version in sorted(versions, key=lambda item: item.code):
        data = version.model_dump(exclude={"source_ref"})
        active = await session.scalar(select(Account).where(
            Account.organization_id == org_id, Account.code == version.code, Account.valid_from <= through,
        ).order_by(Account.valid_from.desc()).limit(1))
        if active is not None:
            if any(getattr(active, key) != value for key, value in data.items()):
                raise service.AccountingError("Действующая версия счёта отличается от согласованной.")
        else:
            if latest is not None and version.valid_from <= latest:
                raise service.AccountingError("Исторический план счетов нужно зарегистрировать до ввода остатков.")
            adoption = await service.catalog_adoption_on(session, org_id, version.valid_from)
            active = Account(organization_id=org_id, **data,
                             catalog_adoption_id=adoption.id if adoption is not None else None)
            session.add(active)
            created.append(version.source_ref)
        admitted.append((version.source_ref, active))
    await session.flush()
    accounts = {source_ref: account.id for source_ref, account in admitted}
    result = {"source_digest": source_digest, "chart_digest": checksum(reviewed_chart), "account_ids": accounts}
    saved = (await session.scalars(select(Audit.detail).where(
        Audit.organization_id == org_id, Audit.action == ACTION,
        Audit.detail["chart_digest"].as_string() == result["chart_digest"],
    ))).one_or_none()
    if saved is not None:
        if any(saved.get(key) != value for key, value in result.items()):
            raise service.AccountingError("Квитанция исторического плана счетов отличается от выбранных версий.")
    else:
        operator = await session.scalar(text("select current_user"))
        service.audit(session, org_id, operator, ACTION, {**result, "created_refs": created})
        await session.flush()
    return result
