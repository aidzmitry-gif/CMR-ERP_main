"""Read verified nonmonetary stock events for existing accounting reports."""

from sqlalchemy import text

from modules.accounting.service import AccountingError


async def report_events(session, org_id, through_date, *, account=None, warehouse=None, sku=None):
    if session.get_bind().dialect.name != "postgresql" or not await session.scalar(text("""
        SELECT to_regprocedure('accounting.quantity_inventory_report_events(integer,date,text,text,text)')
               IS NOT NULL
    """)):
        return ()
    events = (await session.execute(text("""
        SELECT * FROM accounting.quantity_inventory_report_events(:org,:on,:account,:warehouse,:sku)
    """), {"org": org_id, "on": through_date, "account": account, "warehouse": warehouse, "sku": sku})).mappings().all()
    if any(row["title"] is None or row["quantity"] is None or row["quantity"] <= 0 for row in events):
        raise AccountingError("Количественное движение товара требует сверки с учётным основанием")
    return events
