"""Daily certified-user attendance and business-opening state.

The check-in ledger and business-day state are intentionally separate facts:
a successful first check-in writes one attendance record and opens the business
for that user/group/day without an extra confirmation step.
"""
from __future__ import annotations

from datetime import date, datetime

from sqlalchemy.exc import IntegrityError

from app import db
from app.models import CertifiedUserBusinessDay, CertifiedUserCheckinRecord, GroupUser


def record_first_valid_checkin(
    user: GroupUser,
    *,
    checkin_date: date,
    checked_in_at: datetime,
    source: str = "checkin",
) -> bool:
    """Record a successful first check-in and mark that user's business open.

    Returns ``True`` when this call records the day's check-in. Returns ``False``
    when an earlier or concurrent request already recorded it. Callers remain
    responsible for checking group settings, certification and expiry first.
    """
    group_id = int(user.group_id)
    tg_id = int(user.tg_id)
    existing = CertifiedUserCheckinRecord.query.filter_by(
        group_id=group_id, tg_id=tg_id, checkin_date=checkin_date
    ).first()
    if existing:
        return False

    safe_source = source if source in {"command", "keyword"} else "checkin"
    business_day = CertifiedUserBusinessDay.query.filter_by(
        group_id=group_id, tg_id=tg_id, business_date=checkin_date
    ).first()
    if business_day is None:
        business_day = CertifiedUserBusinessDay(
            group_id=group_id,
            tg_id=tg_id,
            business_date=checkin_date,
            is_open=True,
            opened_at=checked_in_at,
            source=safe_source,
        )
        db.session.add(business_day)
    else:
        # The first valid check-in of the day is authoritative and opens business.
        business_day.is_open = True
        business_day.opened_at = checked_in_at
        business_day.source = safe_source

    user.checkin_time = checked_in_at
    user.online = True
    db.session.add(CertifiedUserCheckinRecord(
        group_id=group_id,
        tg_id=tg_id,
        checkin_date=checkin_date,
        checked_in_at=checked_in_at,
        source=safe_source,
    ))
    try:
        db.session.commit()
        return True
    except IntegrityError:
        # A concurrent /checkin can win the unique daily key. Keep its committed
        # result and treat this request as a repeat instead of failing the handler.
        db.session.rollback()
        existing = CertifiedUserCheckinRecord.query.filter_by(
            group_id=group_id, tg_id=tg_id, checkin_date=checkin_date
        ).first()
        if existing:
            return False
        raise
