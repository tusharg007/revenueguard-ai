from sqlalchemy import select, or_, func

from backend.db.orm_models import RecoveryCase, OptOut


async def refresh_history(db, case):
    if case.simulated or case.case_id.startswith("REC-SIM-"):
        return
    match = [RecoveryCase.customer_id == case.customer_id]
    if case.external_order_id:
        match.append(RecoveryCase.external_order_id == case.external_order_id)
    rows = select(func.max(RecoveryCase.retry_count), func.max(RecoveryCase.last_retry_at)).where(
        or_(*match), RecoveryCase.simulated.is_(False))
    count, last = (await db.execute(rows)).one()
    case.retry_count = max(case.retry_count or 0, count or 0)
    case.last_retry_at = last
    if await db.get(OptOut, case.customer_id):
        case.customer_data = dict(case.customer_data, opted_out=True)
