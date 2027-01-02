"""Server-controlled SQL model plans and a durable daily quota."""

import os
from datetime import datetime, timezone
from typing import Literal

from fastapi import HTTPException
from sqlalchemy import and_, case, or_
from sqlalchemy.dialects.postgresql import insert as postgres_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from backend.models import DailyQueryUsage

QueryPlan = Literal["free", "paid"]
DEFAULT_FREE_DAILY_QUERIES = 500


def account_query_plan(user_id: str) -> QueryPlan | None:
    if os.getenv("PUCHOO_QUERY_PLANS_ENABLED", "").strip().lower() not in {"true", "1", "yes"}:
        return None
    paid_ids = {value.strip() for value in os.getenv("PUCHOO_PAID_USER_IDS", "").split(",")}
    return "paid" if user_id in paid_ids else "free"


def free_daily_limit() -> int:
    raw_limit = os.getenv("PUCHOO_FREE_DAILY_QUERIES", str(DEFAULT_FREE_DAILY_QUERIES))
    try:
        return max(1, min(int(raw_limit), 10_000))
    except ValueError:
        return DEFAULT_FREE_DAILY_QUERIES


def charge_free_query(db: Session, user_id: str) -> None:
    """Reserve one request before model work, even across multiple API workers."""
    day = datetime.now(timezone.utc).date()
    limit = free_daily_limit()
    usage = DailyQueryUsage.__table__
    insert = postgres_insert if db.get_bind().dialect.name == "postgresql" else sqlite_insert
    statement = insert(usage).values(user_id=user_id, day=day, count=1)
    statement = statement.on_conflict_do_update(
        index_elements=[usage.c.user_id],
        set_={
            "day": day,
            "count": case((usage.c.day < day, 1), else_=usage.c.count + 1),
        },
        where=or_(usage.c.day < day, and_(usage.c.day == day, usage.c.count < limit)),
    ).returning(usage.c.count)
    reserved = db.execute(statement).scalar_one_or_none()
    db.commit()
    if reserved is None:
        raise HTTPException(
            status_code=429,
            detail=f"You’ve used all {limit:,} free queries for today. Your allowance resets at midnight UTC.",
        )
