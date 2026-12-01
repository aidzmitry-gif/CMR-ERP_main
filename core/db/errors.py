"""Pure SQLSTATE classification for whole-transaction retry boundaries."""

TRANSACTION_RETRY_DETAIL = {
    "code": "transaction_retry_required",
    "retryable": True,
    "retry_scope": "whole_request_new_transaction",
    "message": "Transaction rolled back; retry the complete original request with the same command key.",
}


def sqlstate(error: BaseException) -> str | None:
    """Find the driver's SQLSTATE through SQLAlchemy/driver exception wrappers."""
    pending: list[BaseException] = [error]
    seen: set[int] = set()
    while pending:
        current = pending.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        code = getattr(current, "sqlstate", None) or getattr(current, "pgcode", None)
        if code:
            return code
        for linked in (getattr(current, "orig", None), current.__cause__, current.__context__):
            if isinstance(linked, BaseException):
                pending.append(linked)
    return None


def is_retryable_transaction_error(error: BaseException) -> bool:
    return sqlstate(error) in {"40P01", "40001"}
