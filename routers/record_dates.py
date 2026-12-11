from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from fastapi import HTTPException

REPORT_TZ = ZoneInfo('Asia/Shanghai')


def _date_bound(value, *, next_day=False):
    day = date.fromisoformat(value) + timedelta(days=int(next_day))
    return datetime.combine(day, time.min, REPORT_TZ).astimezone(timezone.utc).replace(tzinfo=None)


def date_range(start_date, end_date):
    try:
        start_at = _date_bound(start_date) if start_date else None
        stop_at = _date_bound(end_date, next_day=True) if end_date else None
    except (ValueError, OverflowError) as exc:
        raise HTTPException(422, '无效的筛选日期') from exc
    if start_at and stop_at and stop_at <= start_at:
        raise HTTPException(422, '结束日期不能早于开始日期')
    return start_at, stop_at


def display_time(value):
    return value.replace(tzinfo=timezone.utc).astimezone(REPORT_TZ).strftime('%Y-%m-%d %H:%M:%S') if value else '—'
