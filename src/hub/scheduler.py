import logging
import time
from datetime import datetime, timedelta, timezone

from sqlalchemy import delete, select

from hub.catalog import DATASETS
from hub.config import get_settings
from hub.db import session_for
from hub.jobs import enqueue_job
from hub.models import ApiRequestLog, ApiResponse, ApiUsageBucket, SyncSchedule
from hub.timeutil import utcnow

logger = logging.getLogger(__name__)


def ensure_schedules(session) -> None:
    for spec in DATASETS.values():
        if not spec.scheduled:
            continue
        if session.get(SyncSchedule, spec.name) is None:
            session.add(
                SyncSchedule(
                    dataset=spec.name,
                    cadence=spec.cadence,
                    hour=spec.hour,
                    minute=spec.minute,
                    interval_minutes=spec.interval_minutes,
                    enabled=True,
                )
            )


_WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")


def attendance_windows(minute: int, settings=None) -> list[dict]:
    """The three attendance windows share one schedule row. Labels follow Settings."""
    settings = settings or get_settings()
    daily_days = settings.attendance_lookback_days + 1
    weekly_days = settings.attendance_weekly_lookback_days + 1
    weekday = _WEEKDAYS[settings.attendance_weekly_weekday]
    return [
        {"kind": "hour", "label": f"Hourly at :{minute:02d}, current day"},
        {
            "kind": "day",
            "label": (
                f"Daily at {settings.attendance_daily_hour:02d}:{settings.attendance_daily_minute:02d}, "
                f"{daily_days} days including today"
            ),
        },
        {
            "kind": "week",
            "label": (
                f"{weekday} at {settings.attendance_weekly_hour:02d}:{settings.attendance_weekly_minute:02d}, "
                f"{weekly_days} days including today"
            ),
        },
    ]


def current_slot(schedule: SyncSchedule, now_local: datetime) -> datetime:
    if schedule.cadence == "daily":
        slot = now_local.replace(hour=schedule.hour or 0, minute=schedule.minute, second=0, microsecond=0)
        if now_local < slot:
            slot -= timedelta(days=1)
        return slot
    if schedule.cadence == "hourly":
        slot = now_local.replace(minute=schedule.minute, second=0, microsecond=0)
        if now_local < slot:
            slot -= timedelta(hours=1)
        return slot
    minutes = schedule.interval_minutes or 15
    epoch = int(now_local.timestamp() // 60)
    bucket = epoch - (epoch % minutes)
    return datetime.fromtimestamp(bucket * 60, tz=now_local.tzinfo)


def _hourly_slot(minute: int, now_local: datetime) -> datetime:
    slot = now_local.replace(minute=minute, second=0, microsecond=0)
    if now_local < slot:
        slot -= timedelta(hours=1)
    return slot


def _clock_reached(now_local: datetime, hour: int, minute: int) -> bool:
    slot = now_local.replace(hour=hour, minute=minute, second=0, microsecond=0)
    return now_local >= slot


def _dated_scope(end, lookback_days: int) -> dict:
    start = end - timedelta(days=lookback_days)
    return {"mode": "full", "date_from": start.isoformat(), "date_to": end.isoformat()}


def _enqueue(session, dataset: str, moment: datetime, scope: dict, key: str) -> int:
    existing = enqueue_job(
        session,
        dataset=dataset,
        trigger="schedule",
        idempotency_key=key,
        scope=scope,
    )
    if existing.created_at >= moment - timedelta(seconds=2) and existing.trigger == "schedule":
        return 1
    return 0


def _enqueue_attendance(session, schedule: SyncSchedule, local: datetime, moment: datetime) -> int:
    """One enabled row gates three windows. Missed slots are not replayed."""
    settings = get_settings()
    created = 0
    end = local.date()
    hour_slot = _hourly_slot(schedule.minute, local)
    created += _enqueue(
        session,
        schedule.dataset,
        moment,
        {"mode": "full", "date_from": end.isoformat(), "date_to": end.isoformat()},
        f"schedule:{schedule.dataset}:hour:{hour_slot.astimezone(timezone.utc).isoformat()}",
    )
    if _clock_reached(local, settings.attendance_daily_hour, settings.attendance_daily_minute):
        created += _enqueue(
            session,
            schedule.dataset,
            moment,
            _dated_scope(end, settings.attendance_lookback_days),
            f"schedule:{schedule.dataset}:day:{end.isoformat()}",
        )
    weekly_day = local.weekday() == settings.attendance_weekly_weekday
    weekly_clock = _clock_reached(local, settings.attendance_weekly_hour, settings.attendance_weekly_minute)
    if weekly_day and weekly_clock:
        year, week, _day = end.isocalendar()
        created += _enqueue(
            session,
            schedule.dataset,
            moment,
            _dated_scope(end, settings.attendance_weekly_lookback_days),
            f"schedule:{schedule.dataset}:week:{year}-W{week:02d}",
        )
    return created


def tick(now: datetime | None = None) -> int:
    settings = get_settings()
    moment = now or utcnow()
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    local = moment.astimezone(settings.zone())
    session = session_for("sync")
    created = 0
    try:
        ensure_schedules(session)
        schedules = session.scalars(select(SyncSchedule).where(SyncSchedule.enabled.is_(True))).all()
        for schedule in schedules:
            spec = DATASETS.get(schedule.dataset)
            if spec is None or spec.blocked:
                continue
            if spec.supports_dates:
                created += _enqueue_attendance(session, schedule, local, moment)
                continue
            slot = current_slot(schedule, local)
            if local < slot:
                continue
            scope: dict = {"mode": "full"}
            key = f"schedule:{schedule.dataset}:{slot.astimezone(timezone.utc).isoformat()}"
            created += _enqueue(session, schedule.dataset, moment, scope, key)
        session.commit()
        _purge(session)
        session.commit()
    finally:
        session.close()
    return created


def _purge(session) -> None:
    settings = get_settings()
    now = utcnow()
    if settings.raw_retention_days:
        cutoff = now - timedelta(days=settings.raw_retention_days)
        session.execute(delete(ApiResponse).where(ApiResponse.fetched_at < cutoff))
    if settings.audit_retention_days:
        cutoff = now - timedelta(days=settings.audit_retention_days)
        admin = session_for("admin")
        try:
            admin.execute(delete(ApiRequestLog).where(ApiRequestLog.requested_at < cutoff))
            admin.execute(delete(ApiUsageBucket).where(ApiUsageBucket.bucket_start < cutoff))
            admin.commit()
        finally:
            admin.close()


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    logger.info("scheduler starting")
    while True:
        tick()
        time.sleep(30)
