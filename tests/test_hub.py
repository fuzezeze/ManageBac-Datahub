import json
from datetime import date, datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select, text

from hub.catalog import DATASETS
from hub.config import get_settings
from hub.connector import AttendanceNotConfigured, ContractError, ManageBacClient, Page, TransientError
from hub.fixtures import demo_attendance_date, resolve_fixture
from hub.db import session_for
from hub.jobs import enqueue_job
from hub.models import (
    AcademicYear,
    ApiResponse,
    AttendanceRecord,
    AttendanceRevision,
    BehaviorNote,
    ClassGroup,
    QualityIssue,
    RelationshipObservation,
    SchoolCalendar,
    SchoolCalendarDay,
    Student,
    StudentClass,
    StudentYearGroup,
    SyncAttempt,
    SyncCheckpoint,
    SyncJob,
    TeacherClass,
    Term,
    YearGroup,
    YearGroupAdvisor,
)
from hub.publish import save_raw
from hub.worker import run_once
from hub.scheduler import tick
from hub.seed import drain
from hub.web.admin_routes import ensure_bootstrap_admin
from hub.web.app import create_app


def truncate() -> None:
    session = session_for("migrate")
    try:
        rows = session.execute(
            text(
                """
                SELECT table_schema, table_name
                FROM information_schema.tables
                WHERE table_schema IN ('hub_raw', 'hub_core', 'hub_ops')
                  AND table_type = 'BASE TABLE'
                  AND table_name <> 'alembic_version'
                """
            )
        ).all()
        session.execute(text("SET FOREIGN_KEY_CHECKS = 0"))
        for schema, name in rows:
            session.execute(text(f"TRUNCATE TABLE {schema}.{name}"))
        session.execute(text("SET FOREIGN_KEY_CHECKS = 1"))
        session.commit()
    finally:
        session.close()


@pytest.fixture(scope="module")
def synced():
    url = session_for("migrate").get_bind().url
    session_for("migrate").close()
    if url.host not in {"127.0.0.1", "localhost", "mysql"}:
        raise RuntimeError("refusing to truncate a non-local database")
    truncate()
    ensure_bootstrap_admin()
    tick()
    drain()
    return True


def test_fixture_sync_publishes_people_and_attendance(synced):
    session = session_for("sync")
    try:
        assert session.scalar(select(func.count()).select_from(Student)) == 3
        ada = session.scalars(select(Student).where(Student.mb_id == "1")).one()
        assert ada.student_id == "S001"
        assert ada.email == "ada.chan@example.edu"
        assert ada.grade == "Grade 10"
        assert ada.standard_status == "enrolled"
        withdrawn = session.scalars(select(Student).where(Student.mb_id == "2")).one()
        assert withdrawn.standard_status == "withdrawn"
        assert withdrawn.withdrawn_on == date(2025, 2, 18)
        graduated = session.scalars(select(Student).where(Student.mb_id == "3")).one()
        assert graduated.standard_status == "graduated"
        assert graduated.graduated_on == date(2026, 7, 15)
        classes = session.scalars(select(StudentClass).where(StudentClass.student_mb_id == "1", StudentClass.member_status == "active")).all()
        assert {row.class_mb_id for row in classes} == {"801", "802"}
        assert {row.class_mb_id: row.level for row in classes} == {"801": "SL", "802": "SL"}
        periods = session.scalars(
            select(AttendanceRecord).where(
                AttendanceRecord.student_mb_id == "1",
                AttendanceRecord.attendance_type == "class",
                AttendanceRecord.class_mb_id == "801",
                AttendanceRecord.business_date == demo_attendance_date(),
            )
        ).all()
        assert {row.period for row in periods} == {"1", "2"}
        unknown = session.scalars(select(AttendanceRecord).where(AttendanceRecord.source_status == "Left-early")).one()
        assert unknown.standard_status == "unknown"
        advisors = session.scalars(select(YearGroupAdvisor)).all()
        advisor_pairs = {(row.teacher_mb_id, row.advisor_role) for row in advisors}
        assert ("99", "homeroom") in advisor_pairs
        assert {("98", "EE"), ("98", "TOK")} <= advisor_pairs
        assert session.scalar(select(func.count()).select_from(TeacherClass).where(TeacherClass.teacher_mb_id == "99")) == 0
        assert session.scalar(select(func.count()).select_from(RelationshipObservation)) == 0
        assert session.scalar(
            select(func.count()).select_from(StudentYearGroup).where(StudentYearGroup.member_status == "active")
        ) == 3
        homeroom = session.scalars(
            select(AttendanceRecord).where(
                AttendanceRecord.attendance_type == "homeroom",
                AttendanceRecord.business_date == demo_attendance_date(),
            )
        ).all()
        assert {(row.student_mb_id, row.source_status, row.standard_status, row.category, row.note) for row in homeroom} == {
            ("1", "Present", "present", None, ""),
            ("2", "Early Leave", "early_leave", None, "left"),
            ("3", "Sick Leave(Excused)", "excused", None, ""),
        }
        class_notes = session.scalars(
            select(AttendanceRecord).where(
                AttendanceRecord.attendance_type == "class",
                AttendanceRecord.business_date == demo_attendance_date(),
            )
        ).all()
        assert { (row.student_mb_id, row.class_mb_id, row.period, row.note) for row in class_notes } >= {
            ("1", "801", "1", "on time"),
            ("1", "801", "2", "bus"),
            ("3", "802", "1", "clinic"),
        }
        notes = session.scalars(select(BehaviorNote).order_by(BehaviorNote.mb_id)).all()
        assert [(row.mb_id, row.student_mb_id, row.notes) for row in notes] == [
            ("9001", "1", "Helped a classmate during lab."),
            ("9002", "1", "Arrived after the second bell."),
        ]
    finally:
        session.close()
    analytics = session_for("analytics")
    try:
        roster = analytics.scalar(text("SELECT COUNT(*) FROM hub_analytics.v_student_roster"))
        assert roster == 3
    finally:
        analytics.close()


def test_second_sync_does_not_duplicate_history(synced):
    session = session_for("sync")
    try:
        before = session.scalar(select(func.count()).select_from(RelationshipObservation))
        before_raw = session.scalar(select(func.count()).select_from(ApiResponse))
        job = enqueue_job(session, dataset="student_classes", trigger="manual", idempotency_key="again-student-classes", scope={"mode": "full"})
        session.commit()
        job_id = job.id
    finally:
        session.close()
    drain()
    session = session_for("sync")
    try:
        assert before == 0
        assert session.scalar(select(func.count()).select_from(RelationshipObservation)) == before
        assert session.scalar(select(func.count()).select_from(ApiResponse)) == before_raw
        assert session.get(SyncJob, job_id).status == "succeeded"
    finally:
        session.close()


def test_attendance_revision_does_not_add_a_second_fact(synced):
    from hub.connector import ManageBacClient
    from hub.fixtures import resolve_fixture
    from hub.jobs import enqueue_job as enqueue
    from hub.worker import run_once

    def resolver(path, params):
        import json

        day = demo_attendance_date().isoformat()
        if path.endswith(f"/classes/801/attendance/date/{day}"):
            return 200, json.dumps(
                {
                    "students": [
                        {"id": 1, "attendance": {"1": {"status": "Absent", "category": "Unexcused"}, "2": {"status": "Late", "category": "In class"}}}
                    ]
                }
            )
        return 200, json.dumps(resolve_fixture(path, params))

    session = session_for("sync")
    try:
        enqueue(
            session,
            dataset="attendance_class",
            trigger="manual",
            idempotency_key="attendance-revision",
            scope={"mode": "full", "date_from": demo_attendance_date().isoformat(), "date_to": demo_attendance_date().isoformat()},
        )
        session.commit()
    finally:
        session.close()
    settings = __import__("hub.config", fromlist=["get_settings"]).get_settings()
    client = ManageBacClient(settings, resolver=resolver)
    assert run_once("revision-worker", client)
    session = session_for("sync")
    try:
        rows = session.scalars(
            select(AttendanceRecord).where(
                AttendanceRecord.student_mb_id == "1",
                AttendanceRecord.class_mb_id == "801",
                AttendanceRecord.business_date == demo_attendance_date(),
                AttendanceRecord.period == "1",
            )
        ).all()
        assert len(rows) == 1
        assert rows[0].source_status == "Absent"
        assert session.scalar(select(func.count()).select_from(AttendanceRevision).where(AttendanceRevision.attendance_record_id == rows[0].id)) == 1
    finally:
        session.close()


UNCONFIGURED = "Attendance is not configured"


def _class_id(path: str) -> str:
    marker = "/classes/" if "/classes/" in path else "classes/"
    return path.split(marker, 1)[1].split("/", 1)[0]


def _class_date_calls(calls) -> list[str]:
    return [path for path, _params in calls if path.startswith("classes/") and "/attendance/date/" in path]


def _present_body() -> str:
    return json.dumps({"students": [{"id": 1, "attendance": {"1": {"status": "Present", "note": "kept"}}}]})


def _clear_class_filters(session=None) -> None:
    own = session is None
    if session is None:
        session = session_for("sync")
    session.execute(text("DELETE FROM hub_ops.sync_checkpoints WHERE scope_key = 'class_filters'"))
    if own:
        session.commit()
        session.close()


def _release_jobs() -> None:
    session = session_for("sync")
    try:
        session.execute(
            text(
                "UPDATE hub_ops.sync_jobs SET status = 'succeeded', locked_by = NULL, "
                "lease_expires_at = NULL, run_after = NULL "
                "WHERE status IN ('queued', 'running', 'retry_wait')"
            )
        )
        session.commit()
    finally:
        session.close()


def _enqueue_dates(dataset: str, start: str, end: str, key: str):
    session = session_for("sync")
    try:
        job = enqueue_job(
            session,
            dataset=dataset,
            trigger="manual",
            idempotency_key=key,
            scope={"mode": "full", "date_from": start, "date_to": end},
        )
        session.commit()
        return job.id
    finally:
        session.close()


def _run_with(job_id, resolver, worker: str) -> ManageBacClient:
    client = ManageBacClient(get_settings(), resolver=resolver)
    assert run_once(worker, client)
    return client


def test_unconfigured_attendance_matches_only_the_exact_error():
    queued: list[tuple[int, str]] = []

    def resolver(_path, _params):
        return queued.pop(0)

    client = ManageBacClient(get_settings(), resolver=resolver)
    exact = json.dumps({"error": UNCONFIGURED})

    def expect(status: int, body: str, *, flag: bool, exc: type[Exception]) -> None:
        queued.append((status, body))
        with pytest.raises(exc) as caught:
            client.get_page("classes/1/attendance/date/2026-01-15", accept_unconfigured_attendance=flag)
        assert type(caught.value) is exc

    expect(400, exact, flag=True, exc=AttendanceNotConfigured)
    expect(400, json.dumps({"error": UNCONFIGURED, "class_id": 1}), flag=True, exc=AttendanceNotConfigured)
    expect(400, exact, flag=False, exc=ContractError)
    expect(400, json.dumps({"error": "Attendance is not configured."}), flag=True, exc=ContractError)
    expect(400, json.dumps({"error": "attendance is not configured"}), flag=True, exc=ContractError)
    expect(400, json.dumps({"error": " Attendance is not configured"}), flag=True, exc=ContractError)
    expect(400, json.dumps({"errors": UNCONFIGURED}), flag=True, exc=ContractError)
    expect(400, json.dumps({"error": {"message": UNCONFIGURED}}), flag=True, exc=ContractError)
    expect(400, UNCONFIGURED, flag=True, exc=ContractError)
    expect(400, json.dumps([UNCONFIGURED]), flag=True, exc=ContractError)
    expect(400, json.dumps({"error": "Something else"}), flag=True, exc=ContractError)
    expect(500, exact, flag=True, exc=TransientError)
    queued.append((200, json.dumps({"students": []})))
    page = client.get_page("classes/1/attendance/date/2026-01-15", accept_unconfigured_attendance=True)
    assert page.status == 200
    assert page.payload == {"students": []}


def test_class_attendance_skips_unconfigured_classes_and_commits_the_rest(synced):
    state = {"skipped": None}

    def resolver(path, _params):
        if "/classes/" in path and "/attendance/date/" in path:
            class_id = _class_id(path)
            if state["skipped"] is None:
                state["skipped"] = class_id
            if class_id == state["skipped"]:
                return 400, json.dumps({"error": UNCONFIGURED})
            return 200, _present_body()
        return 200, json.dumps(resolve_fixture(path, _params))

    job_id = _enqueue_dates("attendance_class", "2026-12-02", "2026-12-03", "attendance-skip-unconfigured")
    client = _run_with(job_id, resolver, "skip-unconfigured")
    session = session_for("sync")
    try:
        owners = list(session.scalars(select(ClassGroup.mb_id)).all())
        skipped = state["skipped"]
        assert skipped in owners
        paths = _class_date_calls(client.calls)
        assert len(paths) == len(owners) * 2 - 1
        assert [_class_id(path) for path in paths].count(skipped) == 1
        job = session.get(SyncJob, job_id)
        assert job.status == "succeeded"
        assert job.counts["skipped_classes"] == [skipped]
        assert job.counts["created"] >= 1
        attempt = session.scalars(select(SyncAttempt).where(SyncAttempt.job_id == job_id)).one()
        assert attempt.status == "succeeded"
        assert attempt.counts["skipped_classes"] == [skipped]
        rows = session.scalars(
            select(AttendanceRecord).where(
                AttendanceRecord.sync_job_id == job_id,
                AttendanceRecord.attendance_type == "class",
            )
        ).all()
        assert rows
        assert {row.class_mb_id for row in rows} == set(owners) - {skipped}
        assert {row.business_date for row in rows} == {date(2026, 12, 2), date(2026, 12, 3)}
        assert all(row.note == "kept" for row in rows)
        raw = session.scalars(select(ApiResponse).where(ApiResponse.job_id == job_id)).all()
        assert raw
        assert all(f"/classes/{skipped}/" not in row.endpoint for row in raw)
    finally:
        session.close()
    again = _enqueue_dates("attendance_class", "2026-12-02", "2026-12-03", "attendance-skip-remembered")
    remembered = _run_with(again, resolver, "skip-remembered")
    session = session_for("sync")
    try:
        remembered_paths = _class_date_calls(remembered.calls)
        assert skipped not in {_class_id(path) for path in remembered_paths}
        assert remembered_paths
        assert session.get(SyncJob, again).status == "succeeded"
        _clear_class_filters(session)
        session.commit()
    finally:
        session.close()


def test_class_attendance_other_400_fails_without_requesting_the_next_class(synced):
    def resolver(path, params):
        if "/classes/" in path and "/attendance/date/" in path:
            return 400, json.dumps({"error": "Attendance is not configured."})
        return 200, json.dumps(resolve_fixture(path, params))

    job_id = _enqueue_dates("attendance_class", "2026-12-04", "2026-12-04", "attendance-other-400")
    client = _run_with(job_id, resolver, "other-400")
    session = session_for("sync")
    try:
        assert len(_class_date_calls(client.calls)) == 1
        job = session.get(SyncJob, job_id)
        assert job.status == "failed"
        assert job.error_code == "contract"
        assert "skipped_classes" not in (job.counts or {})
        assert session.scalar(select(func.count()).select_from(AttendanceRecord).where(AttendanceRecord.sync_job_id == job_id)) == 0
    finally:
        session.close()


def test_class_attendance_stops_the_job_when_a_later_400_is_not_unconfigured(synced):
    state = {"skipped": None}

    def resolver(path, params):
        if "/classes/" in path and "/attendance/date/" in path:
            class_id = _class_id(path)
            if state["skipped"] is None:
                state["skipped"] = class_id
                return 400, json.dumps({"error": UNCONFIGURED})
            return 400, json.dumps({"error": "Something else"})
        return 200, json.dumps(resolve_fixture(path, params))

    _clear_class_filters()
    job_id = _enqueue_dates("attendance_class", "2026-12-07", "2026-12-07", "attendance-skip-then-400")
    client = _run_with(job_id, resolver, "skip-then-400")
    session = session_for("sync")
    try:
        owners = list(session.scalars(select(ClassGroup.mb_id)).all())
        assert len(owners) >= 2
        assert len(_class_date_calls(client.calls)) == 2
        job = session.get(SyncJob, job_id)
        assert job.status == "failed"
        assert job.error_code == "contract"
        assert "skipped_classes" not in (job.counts or {})
        assert session.scalar(select(func.count()).select_from(AttendanceRecord).where(AttendanceRecord.sync_job_id == job_id)) == 0
        _clear_class_filters(session)
        session.commit()
    finally:
        session.close()


def test_class_attendance_5xx_fails_the_job_even_with_the_unconfigured_message(synced):
    def resolver(path, params):
        if "/classes/" in path and "/attendance/date/" in path:
            return 500, json.dumps({"error": UNCONFIGURED})
        return 200, json.dumps(resolve_fixture(path, params))

    job_id = _enqueue_dates("attendance_class", "2026-12-08", "2026-12-08", "attendance-5xx")
    client = _run_with(job_id, resolver, "class-5xx")
    session = session_for("sync")
    try:
        assert len(_class_date_calls(client.calls)) == 1
        job = session.get(SyncJob, job_id)
        assert job.status == "retry_wait"
        assert job.error_code == "transient"
        assert "skipped_classes" not in (job.counts or {})
        assert session.scalar(select(func.count()).select_from(AttendanceRecord).where(AttendanceRecord.sync_job_id == job_id)) == 0
        job.status = "failed"
        job.run_after = None
        session.commit()
    finally:
        session.close()


def test_homeroom_attendance_still_fails_when_attendance_is_not_configured(synced):
    def resolver(path, params):
        if "/homeroom/attendance/date/" in path:
            return 400, json.dumps({"error": UNCONFIGURED})
        return 200, json.dumps(resolve_fixture(path, params))

    job_id = _enqueue_dates("attendance_homeroom", "2026-12-10", "2026-12-10", "homeroom-unconfigured")
    client = _run_with(job_id, resolver, "homeroom-unconfigured")
    session = session_for("sync")
    try:
        homeroom_calls = [path for path, _params in client.calls if "/homeroom/attendance/date/" in path]
        assert len(homeroom_calls) == 1
        job = session.get(SyncJob, job_id)
        assert job.status == "failed"
        assert job.error_code == "contract"
        assert "skipped_classes" not in (job.counts or {})
        assert session.scalar(select(func.count()).select_from(AttendanceRecord).where(AttendanceRecord.sync_job_id == job_id)) == 0
    finally:
        session.close()


def test_courses_stay_blocked_and_api_hides_email_without_contact_scope(synced):
    assert DATASETS["courses"].blocked
    app = create_app()
    client = TestClient(app)
    login = client.post("/admin/api/login", json={"email": "admin@example.com", "password": "change-me"})
    assert login.status_code == 200, login.text
    csrf = login.json()["csrf_token"]
    created = client.post(
        "/admin/api/clients",
        json={
            "name": "portal",
            "scopes": ["students:read", "attendance:read", "academics:read"],
            "requests_per_minute": 10,
            "records_per_day": 20,
            "bytes_per_day": 100000,
        },
        headers={"x-csrf-token": csrf},
    )
    assert created.status_code == 200, created.text
    secret = created.json()["credential"]["secret"]
    listed = client.get("/api/v1/students", headers={"Authorization": f"Bearer {secret}"})
    assert listed.status_code == 200, listed.text
    body = listed.json()
    assert body["meta"]["returned_count"] == 3
    assert "email" not in body["data"][0]
    blocked = client.get("/api/v1/courses", headers={"Authorization": f"Bearer {secret}"})
    assert blocked.status_code == 503
    assert blocked.json()["error"]["code"] == "DATASET_BLOCKED"
    roster = client.get("/admin/api/analytics/summary")
    assert roster.status_code == 200
    assert roster.json()["student_count"] == 3
    assert roster.json()["attendance_rate_published"] is False


def test_attendance_and_behavior_notes_are_served(synced):
    app = create_app()
    client = TestClient(app)
    login = client.post("/admin/api/login", json={"email": "admin@example.com", "password": "change-me"})
    csrf = login.json()["csrf_token"]
    created = client.post(
        "/admin/api/clients",
        json={
            "name": "notes-reader",
            "scopes": ["attendance:read", "behavior:read"],
            "requests_per_minute": 30,
            "records_per_day": 100,
            "bytes_per_day": 100000,
        },
        headers={"x-csrf-token": csrf},
    )
    assert created.status_code == 200, created.text
    secret = created.json()["credential"]["secret"]
    headers = {"Authorization": f"Bearer {secret}"}
    day = demo_attendance_date().isoformat()
    attendance = client.get(f"/api/v1/attendance?date_from={day}&date_to={day}&attendance_type=homeroom", headers=headers)
    assert attendance.status_code == 200, attendance.text
    assert all("note" in item for item in attendance.json()["data"])
    homeroom = {(item["student_mb_id"], item["note"]) for item in attendance.json()["data"]}
    assert ("2", "left") in homeroom
    class_day = client.get(f"/api/v1/attendance?date_from={day}&date_to={day}&attendance_type=class", headers=headers)
    assert class_day.status_code == 200, class_day.text
    assert any(item["note"] == "clinic" for item in class_day.json()["data"])
    behavior = client.get("/api/v1/behavior-notes", headers=headers)
    assert behavior.status_code == 200, behavior.text
    body = behavior.json()
    assert body["meta"]["returned_count"] == 2
    assert {item["notes"] for item in body["data"]} == {
        "Helped a classmate during lab.",
        "Arrived after the second bell.",
    }
    assert "email" not in body["data"][0]


def test_user_can_open_live_reports_only(synced):
    app = create_app()
    admin = TestClient(app)
    login = admin.post("/admin/api/login", json={"email": "admin@example.com", "password": "change-me"})
    csrf = login.json()["csrf_token"]
    catalog = admin.get("/admin/api/analytics/reports")
    assert catalog.status_code == 200, catalog.text
    assert {item["key"] for item in catalog.json()["reports"]} == {
        "student_roster",
        "attendance_daily",
        "student_attendance",
        "teacher_assignments",
    }
    created = admin.post(
        "/admin/api/users",
        json={"email": "viewer@example.com", "password": "change-me-2", "role": "user"},
        headers={"x-csrf-token": csrf},
    )
    assert created.status_code == 200, created.text
    assert created.json()["user"]["role"] == "user"
    assert created.json()["user"]["reports"] == []
    viewer = TestClient(app)
    signed = viewer.post("/admin/api/login", json={"email": "viewer@example.com", "password": "change-me-2"})
    assert signed.status_code == 200, signed.text
    assert signed.json()["role"] == "user"
    assert viewer.get("/admin/api/overview").status_code == 403
    assert viewer.get("/admin/api/clients").status_code == 403
    reports = viewer.get("/admin/api/analytics/reports")
    assert reports.status_code == 200, reports.text
    assert reports.json()["reports"] == []
    blocked = viewer.get("/admin/api/analytics/reports/student_attendance")
    assert blocked.status_code == 403
    unknown = admin.patch(
        f"/admin/api/users/{created.json()['user']['id']}",
        json={"reports": ["not-a-report"]},
        headers={"x-csrf-token": csrf},
    )
    assert unknown.status_code == 400
    granted = admin.patch(
        f"/admin/api/users/{created.json()['user']['id']}",
        json={"reports": ["teacher_assignments", "student_attendance"]},
        headers={"x-csrf-token": csrf},
    )
    assert granted.status_code == 200, granted.text
    assert granted.json()["user"]["reports"] == ["student_attendance", "teacher_assignments"]
    reports = viewer.get("/admin/api/analytics/reports")
    assert {item["key"] for item in reports.json()["reports"]} == {"student_attendance", "teacher_assignments"}
    hidden = viewer.get("/admin/api/analytics/reports/student_roster")
    assert hidden.status_code == 403
    day = demo_attendance_date().isoformat()
    attendance = viewer.get(f"/admin/api/analytics/reports/student_attendance?date_from={day}&date_to={day}&student=Bob")
    assert attendance.status_code == 200, attendance.text
    assert "left" in {row["note"] for row in attendance.json()["data"]}
    teaching = viewer.get("/admin/api/analytics/reports/teacher_assignments?subject=English")
    assert teaching.status_code == 200, teaching.text
    assert any(row["teacher"] == "Ann Lee" and row["subject"] == "English" and row["course"] == "English A" for row in teaching.json()["data"])
    roster = admin.get("/admin/api/analytics/reports/student_roster?student=Ada")
    assert roster.status_code == 200, roster.text
    assert any(row["student_id"] == "S001" for row in roster.json()["data"])
    daily = admin.get(f"/admin/api/analytics/reports/attendance_daily?date_from={day}&date_to={day}")
    assert daily.status_code == 200, daily.text
    assert sum(row["record_count"] for row in daily.json()["data"]) > 0


def test_field_grants_hide_unselected_fields_and_usage_is_counted(synced):
    app = create_app()
    admin = TestClient(app)
    login = admin.post("/admin/api/login", json={"email": "admin@example.com", "password": "change-me"})
    csrf = login.json()["csrf_token"]
    created = admin.post(
        "/admin/api/clients",
        json={
            "name": "status-only",
            "scopes": ["attendance:read"],
            "fields": {"attendance": ["student_mb_id", "status"]},
            "requests_per_minute": 30,
            "records_per_day": 100,
            "bytes_per_day": 100000,
        },
        headers={"x-csrf-token": csrf},
    )
    assert created.status_code == 200, created.text
    secret = created.json()["credential"]["secret"]
    attendance = admin.get(
        f"/api/v1/attendance?date_from={demo_attendance_date().isoformat()}&date_to={demo_attendance_date().isoformat()}",
        headers={"Authorization": f"Bearer {secret}"},
    )
    assert attendance.status_code == 200, attendance.text
    assert attendance.json()["data"]
    assert all(set(item) == {"student_mb_id", "status"} for item in attendance.json()["data"])
    usage = admin.get("/admin/api/usage")
    assert usage.status_code == 200, usage.text
    routes = {row["route"]: row["request_count"] for row in usage.json()["by_route"]}
    assert routes.get("/api/v1/attendance", 0) >= 1
    removed = admin.delete(f"/admin/api/clients/{created.json()['client']['id']}", headers={"x-csrf-token": csrf})
    assert removed.status_code == 200, removed.text


def test_admin_can_set_dataset_sync_frequency(synced):
    app = create_app()
    admin = TestClient(app)
    login = admin.post("/admin/api/login", json={"email": "admin@example.com", "password": "change-me"})
    csrf = login.json()["csrf_token"]
    updated = admin.patch(
        "/admin/api/schedules/behavior_notes",
        json={"cadence": "hourly", "minute": 20, "enabled": True},
        headers={"x-csrf-token": csrf},
    )
    assert updated.status_code == 200, updated.text
    listed = admin.get("/admin/api/schedules")
    row = next(item for item in listed.json()["data"] if item["dataset"] == "behavior_notes")
    assert row["cadence"] == "hourly"
    assert row["minute"] == 20
    assert row["enabled"] is True


def test_attendance_tick_keeps_three_windows_on_one_row(synced):
    from datetime import datetime, timedelta

    from hub.config import get_settings
    from hub.timeutil import utcnow
    from hub.worker import claim_job

    zone = get_settings().zone()
    sunday = datetime(2026, 12, 6, 4, 30, tzinfo=zone)
    tick(sunday)
    tick(sunday)
    session = session_for("sync")
    try:
        class_rows = [
            row
            for row in session.scalars(select(SyncJob).where(SyncJob.dataset == "attendance_class")).all()
            if row.scope.get("date_to") == "2026-12-06"
        ]
        by_start = {row.scope["date_from"]: row for row in class_rows}
        assert set(by_start) == {"2026-12-06", "2026-11-29", "2026-11-06"}
        assert ":hour:" in by_start["2026-12-06"].idempotency_key
        assert by_start["2026-11-29"].idempotency_key == "schedule:attendance_class:day:2026-12-06"
        year, week, _weekday = date(2026, 12, 6).isocalendar()
        assert by_start["2026-11-06"].idempotency_key == f"schedule:attendance_class:week:{year}-W{week:02d}"
        homeroom = {
            row.scope["date_from"]
            for row in session.scalars(select(SyncJob).where(SyncJob.dataset == "attendance_homeroom")).all()
            if row.scope.get("date_to") == "2026-12-06"
        }
        assert homeroom == set(by_start)
        notes = session.scalars(select(SyncJob).where(SyncJob.dataset == "behavior_notes")).all()
        assert notes
        assert all(":hour:" not in row.idempotency_key and ":week:" not in row.idempotency_key for row in notes)
        assert session.scalar(select(func.count()).select_from(SyncJob).where(SyncJob.dataset == "courses")) == 0
        weekly = by_start["2026-11-06"]
        weekly.status = "running"
        weekly.locked_by = "window-hold"
        weekly.lease_expires_at = utcnow() + timedelta(hours=1)
        session.commit()
        held_id = weekly.id
        week_keys = {
            row.idempotency_key
            for row in session.scalars(select(SyncJob).where(SyncJob.dataset == "attendance_class")).all()
            if ":week:" in row.idempotency_key
        }
    finally:
        session.close()

    session = session_for("sync")
    try:
        claimed_other = 0
        for _ in range(40):
            claimed = claim_job(session, "window-probe")
            if claimed is None:
                break
            assert claimed.dataset != "attendance_class"
            claimed_other += 1
            claimed.status = "succeeded"
            claimed.locked_by = None
            claimed.lease_expires_at = None
            session.commit()
        assert claimed_other >= 1
        waiting = [
            row.scope["date_from"]
            for row in session.scalars(select(SyncJob).where(SyncJob.dataset == "attendance_class", SyncJob.status == "queued")).all()
            if row.scope.get("date_to") == "2026-12-06"
        ]
        assert set(waiting) == {"2026-12-06", "2026-11-29"}
        held = session.get(SyncJob, held_id)
        held.status = "queued"
        held.locked_by = None
        held.lease_expires_at = None
        session.commit()
    finally:
        session.close()

    tick(datetime(2026, 12, 7, 10, 0, tzinfo=zone))
    tick(datetime(2026, 12, 1, 2, 30, tzinfo=zone))
    session = session_for("sync")
    try:
        rows = session.scalars(select(SyncJob).where(SyncJob.dataset == "attendance_class")).all()
        monday = [row for row in rows if row.scope.get("date_to") == "2026-12-07"]
        assert {row.scope["date_from"] for row in monday} == {"2026-12-07", "2026-11-30"}
        assert all(":week:" not in row.idempotency_key for row in monday)
        keys = {row.idempotency_key for row in rows}
        assert "schedule:attendance_class:day:2026-12-01" not in keys
        assert week_keys == {row.idempotency_key for row in rows if ":week:" in row.idempotency_key}
        session.execute(
            text(
                "UPDATE hub_ops.sync_jobs SET status = 'succeeded', locked_by = NULL, lease_expires_at = NULL "
                "WHERE status IN ('queued', 'running', 'retry_wait')"
            )
        )
        session.commit()
    finally:
        session.close()


def test_attendance_schedule_stays_one_switch(synced):
    app = create_app()
    admin = TestClient(app)
    login = admin.post("/admin/api/login", json={"email": "admin@example.com", "password": "change-me"})
    csrf = login.json()["csrf_token"]
    headers = {"x-csrf-token": csrf}
    listed = admin.get("/admin/api/schedules")
    row = next(item for item in listed.json()["data"] if item["dataset"] == "attendance_class")
    assert [item["kind"] for item in row["windows"]] == ["hour", "day", "week"]
    assert row["windows"][0]["label"] == "Hourly at :15, current day"
    assert row["windows"][1]["label"] == "Daily at 03:00, 8 days including today"
    assert row["windows"][2]["label"] == "Sunday at 04:00, 31 days including today"
    rejected = admin.patch(
        "/admin/api/schedules/attendance_class",
        json={"cadence": "daily", "hour": 2, "minute": 0, "enabled": True},
        headers=headers,
    )
    assert rejected.status_code == 400
    assert rejected.json()["error"]["code"] == "CADENCE_INVALID"
    updated = admin.patch(
        "/admin/api/schedules/attendance_class",
        json={"cadence": "hourly", "minute": 15, "enabled": True},
        headers=headers,
    )
    assert updated.status_code == 200, updated.text
    assert updated.json()["cadence"] == "hourly"
    assert updated.json()["minute"] == 15
    assert len(updated.json()["windows"]) == 3
    too_long = admin.post(
        "/admin/api/jobs",
        json={
            "dataset": "attendance_class",
            "mode": "full",
            "date_from": "2025-01-01",
            "date_to": "2026-01-06",
            "idempotency_key": "attendance-over-370",
        },
        headers=headers,
    )
    assert too_long.status_code == 400
    assert too_long.json()["error"]["code"] == "DATE_RANGE_INVALID"


def test_cursor_cannot_be_reused_for_a_different_filter(synced):
    app = create_app()
    client = TestClient(app)
    login = client.post("/admin/api/login", json={"email": "admin@example.com", "password": "change-me"})
    csrf = login.json()["csrf_token"]
    created = client.post(
        "/admin/api/clients",
        json={
            "name": "pager",
            "scopes": ["students:read"],
            "requests_per_minute": 30,
            "records_per_day": 100,
            "bytes_per_day": 100000,
        },
        headers={"x-csrf-token": csrf},
    )
    secret = created.json()["credential"]["secret"]
    first = client.get("/api/v1/students?limit=1", headers={"Authorization": f"Bearer {secret}"})
    cursor = first.json()["meta"]["next_cursor"]
    assert cursor
    reused = client.get(f"/api/v1/students?limit=1&cursor={cursor}&year_group_id=999", headers={"Authorization": f"Bearer {secret}"})
    assert reused.status_code == 400
    assert reused.json()["error"]["code"] == "CURSOR_INVALID"


def test_quota_blocks_the_second_wave(synced):
    app = create_app()
    client = TestClient(app)
    login = client.post("/admin/api/login", json={"email": "admin@example.com", "password": "change-me"})
    csrf = login.json()["csrf_token"]
    created = client.post(
        "/admin/api/clients",
        json={
            "name": "limited",
            "scopes": ["students:read"],
            "requests_per_minute": 10,
            "records_per_day": 3,
            "bytes_per_day": 100000,
        },
        headers={"x-csrf-token": csrf},
    )
    secret = created.json()["credential"]["secret"]
    headers = {"Authorization": f"Bearer {secret}"}
    assert client.get("/api/v1/students", headers=headers).status_code == 200
    blocked = client.get("/api/v1/students", headers=headers)
    assert blocked.status_code == 429
    assert blocked.json()["error"]["code"] == "QUOTA_EXCEEDED"


def _fixture_resolver(extra=None):
    def resolver(path, params):
        if extra is not None:
            handled = extra(path, params)
            if handled is not None:
                return handled
        return 200, json.dumps(resolve_fixture(path, params))

    return resolver


def test_school_calendar_defines_attendance_days(synced):
    session = session_for("sync")
    try:
        calendar = session.scalars(select(SchoolCalendar).where(SchoolCalendar.program_code == "diploma")).one()
        assert calendar.academic_year_mb_id == "100"
        assert calendar.start_date == date(2026, 8, 15)
        assert calendar.end_date == date(2027, 6, 20)
        assert calendar.calendar_type == "rotation"
        assert calendar.rotation_cycle == 5
        assert calendar.ignore_holidays is False
        assert calendar.days_off == ["2026-12-25"]
        opening = date(2026, 8, 15)
        holiday = date(2026, 12, 25)
        stored = set(
            session.scalars(
                select(SchoolCalendarDay.calendar_date).where(SchoolCalendarDay.program_code == "diploma")
            ).all()
        )
        term = session.scalars(select(Term).where(Term.mb_id == "201")).one()
        assert term.starts_on == opening
        if opening != demo_attendance_date():
            assert opening not in stored
        if holiday != demo_attendance_date():
            assert holiday not in stored
        monday = session.scalars(
            select(SchoolCalendarDay).where(
                SchoolCalendarDay.program_code == "diploma",
                SchoolCalendarDay.calendar_date == date(2026, 8, 17),
            )
        ).one()
        assert monday.rotation_day
        assert date(2026, 12, 5) not in stored
        assert date(2026, 12, 4) in stored
    finally:
        session.close()

    _release_jobs()
    _clear_class_filters()
    weekend = _enqueue_dates("attendance_class", "2026-12-05", "2026-12-06", "attendance-weekend")
    weekend_client = _run_with(weekend, _fixture_resolver(), "weekend-class")
    assert _class_date_calls(weekend_client.calls) == []
    homeroom = _enqueue_dates("attendance_homeroom", "2026-12-05", "2026-12-06", "homeroom-weekend")
    homeroom_client = _run_with(homeroom, _fixture_resolver(), "weekend-homeroom")
    assert [path for path, _params in homeroom_client.calls if "/homeroom/attendance/date/" in path] == []

    session = session_for("sync")
    try:
        year = AcademicYear(
            school_id="school",
            program_code="ibpyp",
            mb_id="777",
            name="PYP",
            starts_on=date(2026, 8, 1),
            ends_on=date(2027, 6, 30),
            active=True,
            ingested_at=datetime.now(timezone.utc),
            last_seen_at=datetime.now(timezone.utc),
            normalized_updated_at=datetime.now(timezone.utc),
            sync_job_id=weekend,
        )
        session.add(year)
        klass = session.scalars(select(ClassGroup).where(ClassGroup.mb_id == "802")).one()
        original_program = klass.program_code
        klass.program_code = "ibpyp"
        session.commit()
    finally:
        session.close()

    def ibpyp_calendar(path, _params):
        if "/programs/ibpyp/" in path and path.endswith("/calendar"):
            return 200, json.dumps(
                {
                    "start_date": "2026-08-01",
                    "end_date": "2027-06-30",
                    "calendar_type": "rotation",
                    "rotation_cycle": 1,
                    "ignore_holidays": False,
                    "days_off": [],
                    "dates": [{"date": "2026-12-05", "rotation_day": "A"}],
                }
            )
        return None

    try:
        session = session_for("sync")
        try:
            job = enqueue_job(
                session,
                dataset="school_calendars",
                trigger="manual",
                idempotency_key="calendar-ibpyp",
                scope={"mode": "full"},
            )
            session.commit()
            cal_job = job.id
        finally:
            session.close()
        _run_with(cal_job, _fixture_resolver(ibpyp_calendar), "calendar-ibpyp")
        session = session_for("sync")
        try:
            ibpyp_days = set(
                session.scalars(
                    select(SchoolCalendarDay.calendar_date).where(SchoolCalendarDay.program_code == "ibpyp")
                ).all()
            )
            assert ibpyp_days == {date(2026, 12, 5)}
            row = session.scalars(
                select(SchoolCalendarDay).where(SchoolCalendarDay.program_code == "ibpyp")
            ).one()
            assert row.rotation_day == "A"
        finally:
            session.close()

        saturday = _enqueue_dates("attendance_class", "2026-12-05", "2026-12-05", "attendance-ibpyp-saturday")
        saturday_client = _run_with(saturday, _fixture_resolver(), "ibpyp-saturday")
        assert {_class_id(path) for path in _class_date_calls(saturday_client.calls)} == {"802"}

        friday = _enqueue_dates("attendance_class", "2026-12-04", "2026-12-04", "attendance-diploma-friday")
        friday_client = _run_with(friday, _fixture_resolver(), "diploma-friday")
        assert {_class_id(path) for path in _class_date_calls(friday_client.calls)} == {"801"}
    finally:
        session = session_for("sync")
        try:
            klass = session.scalars(select(ClassGroup).where(ClassGroup.mb_id == "802")).one()
            klass.program_code = original_program
            session.execute(text("DELETE FROM hub_core.school_calendar_days WHERE program_code = 'ibpyp'"))
            session.execute(text("DELETE FROM hub_core.school_calendars WHERE program_code = 'ibpyp'"))
            session.execute(text("DELETE FROM hub_core.academic_years WHERE mb_id = '777'"))
            session.commit()
        finally:
            session.close()


def test_live_calendar_shape_and_unknown_program_404(synced):
    def resolver(path, params):
        if "/academic-years/27326/calendar" in path:
            return 400, json.dumps({"error": "Attendance is not configured"})
        if "/programs/myp/" in path and path.endswith("/calendar"):
            return 404, json.dumps({"error": "Couldn't find Program for code myp"})
        if "/programs/ps/" in path and path.endswith("/calendar"):
            return 200, json.dumps(
                {
                    "calendar": {
                        "start_date": "2024-08-01",
                        "end_date": "2025-06-30",
                        "calendar_type": "regular",
                        "dates": [{"date": "2024-08-14"}],
                    }
                }
            )
        return 200, json.dumps(resolve_fixture(path, params))

    _release_jobs()
    now = datetime.now(timezone.utc)
    session = session_for("sync")
    try:
        anchor = session.scalars(select(SyncJob.id)).first()
        for mb_id, program in (("92448", "ps"), ("229", "myp"), ("27326", "diploma")):
            session.add(
                AcademicYear(
                    school_id=get_settings().school_id,
                    program_code=program,
                    mb_id=mb_id,
                    name=program,
                    starts_on=date(2024, 8, 1),
                    ends_on=date(2025, 6, 30),
                    active=False,
                    ingested_at=now,
                    last_seen_at=now,
                    normalized_updated_at=now,
                    sync_job_id=anchor,
                )
            )
        job = enqueue_job(
            session,
            dataset="school_calendars",
            trigger="manual",
            idempotency_key="calendar-live-shape",
            scope={"mode": "full"},
        )
        session.commit()
        job_id = job.id
    finally:
        session.close()
    try:
        client = _run_with(job_id, resolver, "calendar-live-shape")
        calendar_calls = [path for path, _params in client.calls if path.endswith("/calendar")]
        assert any("/academic-years/27326/" in path for path in calendar_calls)
        assert any("/academic-years/92448/" in path for path in calendar_calls)
        assert any("/programs/diploma/academic-years/100/" in path for path in calendar_calls)
        session = session_for("sync")
        try:
            assert session.get(SyncJob, job_id).status == "succeeded"
            assert (
                session.scalar(
                    select(func.count())
                    .select_from(SchoolCalendar)
                    .where(SchoolCalendar.academic_year_mb_id == "27326")
                )
                == 0
            )
            unavailable = session.scalars(
                select(QualityIssue).where(QualityIssue.job_id == job_id, QualityIssue.code == "calendar_unavailable")
            ).one()
            assert unavailable.mb_id == "27326"
            day = session.scalars(
                select(SchoolCalendarDay).where(
                    SchoolCalendarDay.program_code == "ps",
                    SchoolCalendarDay.academic_year_mb_id == "92448",
                    SchoolCalendarDay.calendar_date == date(2024, 8, 14),
                )
            ).one()
            assert day.rotation_day is None
            assert (
                session.scalar(
                    select(func.count()).select_from(SchoolCalendar).where(SchoolCalendar.program_code == "myp")
                )
                == 0
            )
            issue = session.scalars(
                select(QualityIssue).where(QualityIssue.job_id == job_id, QualityIssue.code == "calendar_missing")
            ).one()
            assert issue.mb_id == "229"
        finally:
            session.close()
    finally:
        session = session_for("sync")
        try:
            session.execute(text("DELETE FROM hub_core.school_calendar_days WHERE program_code = 'ps'"))
            session.execute(text("DELETE FROM hub_core.school_calendars WHERE program_code = 'ps'"))
            session.execute(text("DELETE FROM hub_core.school_calendar_days WHERE academic_year_mb_id = '27326'"))
            session.execute(text("DELETE FROM hub_core.school_calendars WHERE academic_year_mb_id = '27326'"))
            session.execute(text("DELETE FROM hub_core.academic_years WHERE mb_id IN ('92448', '229', '27326')"))
            session.commit()
        finally:
            session.close()


def test_empty_attendance_is_not_stored_and_known_statuses_map(synced):
    def resolver(path, params):
        if "/homeroom/attendance/date/" in path:
            return 200, json.dumps(
                {
                    "students": [
                        {"id": 1, "attendance": {"status": "", "note": "not called"}},
                        {"id": 2, "attendance": {"status": "Fieldtrip", "category": {"status": 12}, "note": "museum"}},
                        {"id": 3, "attendance": {"status": "AM Absent"}},
                    ]
                }
            )
        return 200, json.dumps(resolve_fixture(path, params))

    _release_jobs()
    job_id = _enqueue_dates("attendance_homeroom", "2026-12-11", "2026-12-11", "homeroom-blank-and-mapped")
    _run_with(job_id, resolver, "homeroom-mapped")
    session = session_for("sync")
    try:
        rows = session.scalars(
            select(AttendanceRecord).where(
                AttendanceRecord.sync_job_id == job_id,
                AttendanceRecord.attendance_type == "homeroom",
            )
        ).all()
        assert {(row.student_mb_id, row.source_status, row.standard_status, row.category) for row in rows} == {
            ("2", "Fieldtrip", "field_trip", None),
            ("3", "AM Absent", "absent", None),
        }
        unknown = session.scalar(
            select(func.count()).select_from(QualityIssue).where(
                QualityIssue.job_id == job_id,
                QualityIssue.code == "unknown_status",
            )
        )
        assert unknown == 0
    finally:
        session.close()


def test_class_with_no_marks_is_skipped_on_the_next_hourly_run(synced):
    def resolver(path, params):
        if "/classes/" in path and "/attendance/date/" in path:
            if _class_id(path) == "802":
                return 200, json.dumps({"students": [{"id": 1, "attendance": {}}]})
            return 200, _present_body()
        return 200, json.dumps(resolve_fixture(path, params))

    _release_jobs()
    _clear_class_filters()
    job_id = _enqueue_dates("attendance_class", "2026-12-02", "2026-12-04", "attendance-learn-empty")
    _run_with(job_id, resolver, "learn-empty")
    session = session_for("sync")
    try:
        cursor = session.scalars(
            select(SyncCheckpoint).where(
                SyncCheckpoint.dataset == "attendance_class",
                SyncCheckpoint.scope_key == "class_filters",
            )
        ).one()
        assert cursor.cursor["no_marks"] == ["802"]
        job = enqueue_job(
            session,
            dataset="attendance_class",
            trigger="schedule",
            idempotency_key="attendance-hourly-skip-empty",
            scope={"mode": "full", "date_from": "2026-12-04", "date_to": "2026-12-04"},
        )
        session.commit()
        hourly_id = job.id
    finally:
        session.close()
    client = _run_with(hourly_id, resolver, "hourly-skip-empty")
    assert {_class_id(path) for path in _class_date_calls(client.calls)} == {"801"}
    _clear_class_filters()


def test_student_class_sync_resumes_after_the_last_committed_class(synced):
    state = {"failed": False}

    def resolver(path, params):
        if path.endswith("/classes/802/students") and not state["failed"]:
            state["failed"] = True
            return 500, "{}"
        return 200, json.dumps(resolve_fixture(path, params))

    _release_jobs()
    session = session_for("sync")
    try:
        job = enqueue_job(
            session,
            dataset="student_classes",
            trigger="manual",
            idempotency_key="student-classes-resume",
            scope={"mode": "full"},
        )
        session.commit()
        job_id = job.id
    finally:
        session.close()
    first = _run_with(job_id, resolver, "classes-resume-1")
    assert any(path.endswith("classes/801/students") for path, _params in first.calls)
    assert any(path.endswith("classes/802/students") for path, _params in first.calls)
    session = session_for("sync")
    try:
        job = session.get(SyncJob, job_id)
        assert job.status == "retry_wait"
        job.run_after = datetime.now(timezone.utc) - timedelta(seconds=5)
        session.commit()
    finally:
        session.close()
    second = _run_with(job_id, _fixture_resolver(), "classes-resume-2")
    assert not any(path.endswith("classes/801/students") for path, _params in second.calls)
    assert any(path.endswith("classes/802/students") for path, _params in second.calls)
    session = session_for("sync")
    try:
        assert session.get(SyncJob, job_id).status == "succeeded"
    finally:
        session.close()


def test_membership_changes_are_the_only_relationship_observations(synced):
    _release_jobs()
    session = session_for("sync")
    try:
        before = session.scalar(select(func.count()).select_from(RelationshipObservation))
        job = enqueue_job(
            session,
            dataset="student_classes",
            trigger="manual",
            idempotency_key="student-classes-drop-member",
            scope={"mode": "full"},
        )
        session.commit()
        job_id = job.id
    finally:
        session.close()

    def resolver(path, params):
        if path.endswith("/classes/801/students"):
            return 200, json.dumps(
                {"student_ids": [1], "memberships": [{"student_id": 1, "level": "SL"}]}
            )
        return 200, json.dumps(resolve_fixture(path, params))

    _run_with(job_id, resolver, "drop-member")
    session = session_for("sync")
    try:
        assert session.scalar(select(func.count()).select_from(RelationshipObservation)) == before + 1
        removed = session.scalars(
            select(StudentClass).where(StudentClass.class_mb_id == "801", StudentClass.student_mb_id == "2")
        ).one()
        assert removed.member_status == "removed"
        observation = session.scalars(select(RelationshipObservation)).one()
        assert observation.relation_type == "student_class"
        assert observation.student_mb_id == "2"
        assert observation.member_status == "removed"
        assert observation.observed_to is None
    finally:
        session.close()
    _release_jobs()
    session = session_for("sync")
    try:
        restore = enqueue_job(
            session,
            dataset="student_classes",
            trigger="manual",
            idempotency_key="student-classes-restore-member",
            scope={"mode": "full"},
        )
        session.commit()
        restore_id = restore.id
    finally:
        session.close()
    _run_with(restore_id, _fixture_resolver(), "restore-member")
    session = session_for("sync")
    try:
        restored = session.scalars(
            select(StudentClass).where(StudentClass.class_mb_id == "801", StudentClass.student_mb_id == "2")
        ).one()
        assert restored.member_status == "active"
    finally:
        session.close()


def test_year_group_membership_uses_student_ids_from_the_list(synced):
    calls = []

    def resolver(path, params):
        if "/year-groups/" in path and path.endswith("/students"):
            calls.append(path)
            return 500, "{}"
        return 200, json.dumps(resolve_fixture(path, params))

    _release_jobs()
    session = session_for("sync")
    try:
        group = session.scalars(select(YearGroup).where(YearGroup.mb_id == "501")).one()
        assert group.student_ids == ["1", "2", "3"]
        job = enqueue_job(
            session,
            dataset="student_year_groups",
            trigger="manual",
            idempotency_key="year-groups-from-ids",
            scope={"mode": "full"},
        )
        session.commit()
        job_id = job.id
    finally:
        session.close()
    _run_with(job_id, resolver, "year-group-ids")
    assert calls == []
    session = session_for("sync")
    try:
        assert session.get(SyncJob, job_id).status == "succeeded"
        assert session.scalar(
            select(func.count()).select_from(StudentYearGroup).where(StudentYearGroup.member_status == "active")
        ) == 3
    finally:
        session.close()


def test_scheduled_behavior_notes_follow_the_checkpoint(synced):
    seen = {}

    def resolver(path, params):
        if path.endswith("/behavior/notes"):
            seen["params"] = dict(params)
        return 200, json.dumps(resolve_fixture(path, params))

    _release_jobs()
    session = session_for("sync")
    try:
        job = enqueue_job(
            session,
            dataset="behavior_notes",
            trigger="schedule",
            idempotency_key="behavior-notes-incremental",
            scope={"mode": "full"},
        )
        session.commit()
        job_id = job.id
    finally:
        session.close()
    _run_with(job_id, resolver, "notes-incremental")
    assert "modified_since" in seen["params"]
    session = session_for("sync")
    try:
        assert session.get(SyncJob, job_id).status == "succeeded"
    finally:
        session.close()


def test_raw_pages_drop_unused_identity_fields_and_skip_a_repeat(synced):
    payload = {
        "students": [
            {
                "id": 1,
                "first_name": "Ada",
                "other_name": "keep-me-token",
                "national_id": "NID-SECRET",
                "gender": "F",
                "birthday": "2010-01-02",
                "phone_number": "555",
                "street_address": "1 Secret Road",
                "photo_url": "https://example.test/secret.jpg",
            }
        ],
        "meta": {"current_page": 1, "total_pages": 1},
    }
    body = json.dumps(payload)
    page = Page("/v2p3/students", {"page": 1, "per_page": 100}, 200, body, payload, 1)
    session = session_for("sync")
    try:
        save_raw(session, school_id="school", job_id=session.scalars(select(SyncJob.id)).first(), page=page)
        save_raw(session, school_id="school", job_id=session.scalars(select(SyncJob.id)).first(), page=page)
        stored = session.scalars(select(ApiResponse).where(ApiResponse.endpoint == "/v2p3/students")).all()
        matches = [row for row in stored if "keep-me-token" in row.body]
        assert len(matches) == 1
        assert "NID-SECRET" not in matches[0].body
        assert "national_id" not in matches[0].body
        assert "1 Secret Road" not in matches[0].body
        assert "photo_url" not in matches[0].body
        note = {
            "behavior_notes": [
                {"id": 1, "student_id": "S001", "notes": "Kept", "preferred_name": "SECRET-NAME"}
            ],
            "meta": {"current_page": 1, "total_pages": 1, "next_page": None},
        }
        note_body = json.dumps(note)
        note_page = Page("/v2p3/behavior/notes", {"page": 1}, 200, note_body, note, 1)
        save_raw(session, school_id="school", job_id=matches[0].job_id, page=note_page)
        saved = session.scalars(
            select(ApiResponse).where(ApiResponse.endpoint == "/v2p3/behavior/notes", ApiResponse.body.contains("Kept"))
        ).all()
        assert saved
        assert all("SECRET-NAME" not in row.body and "preferred_name" not in row.body for row in saved)
    finally:
        session.close()
