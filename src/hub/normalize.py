import json
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any


STUDENT_STATUS = {
    "enrolled": "enrolled",
    "withdrawn": "withdrawn",
    "graduated": "graduated",
    "archived": "archived",
    "deleted": "deleted",
}

ATTENDANCE_STATUS = {
    "present": "present",
    "p": "present",
    "absent": "absent",
    "a": "absent",
    "am absent": "absent",
    "late": "late",
    "l": "late",
    "tardy": "late",
    "excused": "excused",
    "early leave": "early_leave",
    "sick leave": "excused",
    "sick leave(excused)": "excused",
    "sick leave (excused)": "excused",
    "casual leave (excused)": "excused",
    "casual leave(excused)": "excused",
    "fieldtrip": "field_trip",
    "field trip": "field_trip",
}

# Identity fields the core tables do not use. Drop them before a raw page is stored.
STUDENT_PRIVATE_FIELDS = frozenset(
    {
        "gender",
        "birthday",
        "phone_number",
        "mobile_phone_number",
        "national_id",
        "street_address",
        "street_address_ii",
        "city",
        "state",
        "zipcode",
        "country",
        "photo_url",
        "parent_ids",
        "nationalities",
        "languages",
    }
)
NOTE_PRIVATE_FIELDS = frozenset({"preferred_name"})


class ShapeError(ValueError):
    """The payload does not match the endpoint contract. Do not publish it."""


@dataclass
class BehaviorNoteDraft:
    mb_id: str
    student_id: str | None
    email: str | None
    first_name: str | None
    last_name: str | None
    grade: str | None
    incident_time: datetime | None
    behavior_type: str | None
    notes: str | None
    next_step: str | None
    next_step_date: date | None
    reported_by: str | None
    homeroom_advisor: str | None
    author_id: str | None
    visible_to_parents: bool | None
    visible_to_students: bool | None
    source_created_at: datetime | None
    source_updated_at: datetime | None


@dataclass
class AttendanceDraft:
    attendance_type: str
    student_mb_id: str
    business_date: date
    class_mb_id: str | None
    year_group_mb_id: str | None
    period: str
    source_status: str | None
    standard_status: str
    category: str | None
    note: str | None
    source_record_id: str | None


def parse_timestamp(value: Any) -> datetime | None:
    if value is None or value == "":
        return None
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed


def parse_date(value: Any) -> date | None:
    if value is None or value == "":
        return None
    if not isinstance(value, str):
        return None
    try:
        return date.fromisoformat(value[:10])
    except ValueError:
        return None


def derive_person_status(source: Any, archived: Any, *, withdrawn_on: Any = None, graduated_on: Any = None) -> str:
    if isinstance(source, str) and source.strip():
        return STUDENT_STATUS.get(source.strip().lower(), "unknown")
    if _has_date(graduated_on):
        return "graduated"
    if _has_date(withdrawn_on):
        return "withdrawn"
    if archived is True:
        return "archived"
    if archived is False:
        return "active"
    return "unspecified"


def _has_date(value: Any) -> bool:
    if isinstance(value, datetime):
        return True
    if isinstance(value, date):
        return True
    return parse_date(value) is not None


def standardize_attendance(source: Any) -> str:
    if not isinstance(source, str) or not source.strip():
        return "unknown"
    return ATTENDANCE_STATUS.get(source.strip().lower(), "unknown")


def attendance_status_text(source: Any) -> str | None:
    """Blank or missing status means the roll was not taken. Callers should not store a row."""
    if not isinstance(source, str) or not source.strip():
        return None
    return source.strip()


def redact_stored_payload(endpoint: str, payload: dict, body_text: str) -> tuple[dict, str]:
    """Return the payload and body to keep. Unchanged pages keep their original bytes."""
    path = endpoint.split("?", 1)[0]
    fields: frozenset[str] = frozenset()
    if path.endswith("/behavior/notes"):
        fields = NOTE_PRIVATE_FIELDS
    elif path.endswith("/students") and "/classes/" not in path:
        fields = STUDENT_PRIVATE_FIELDS
    if not fields:
        return payload, body_text
    cleaned, removed = _strip_fields(payload, fields)
    if not removed or not isinstance(cleaned, dict):
        return payload, body_text
    return cleaned, json.dumps(cleaned, separators=(",", ":"), ensure_ascii=False)


def _strip_fields(value: Any, fields: frozenset[str]) -> tuple[Any, bool]:
    if isinstance(value, dict):
        removed = False
        cleaned: dict[str, Any] = {}
        for key, item in value.items():
            if key in fields:
                removed = True
                continue
            child, child_removed = _strip_fields(item, fields)
            removed = removed or child_removed
            cleaned[key] = child
        return cleaned, removed
    if isinstance(value, list):
        removed = False
        cleaned_list = []
        for item in value:
            child, child_removed = _strip_fields(item, fields)
            removed = removed or child_removed
            cleaned_list.append(child)
        return cleaned_list, removed
    return value, False


def category_name(value: Any) -> str | None:
    """A numeric category.status is an internal code, not a category name."""
    if value is None or value == "":
        return None
    if isinstance(value, str):
        return value
    if isinstance(value, (int, float)):
        return None
    if isinstance(value, dict):
        for key in ("name", "title"):
            name = value.get(key)
            if isinstance(name, str) and name.strip():
                return name
        status = value.get("status")
        if isinstance(status, str) and status.strip():
            return status
        return None
    return str(value)


def string_id(value: Any) -> str:
    if value is None or value == "":
        raise ShapeError("missing source id")
    return str(value)


def present_string(payload: dict, key: str, current: str | None) -> str | None:
    """Keep the stored value when ManageBac omits a null field."""
    if key not in payload:
        return current
    value = payload[key]
    if value is None:
        return None
    return str(value)


def present_bool(payload: dict, key: str, current: bool | None) -> bool | None:
    if key not in payload:
        return current
    value = payload[key]
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    raise ShapeError(f"{key} must be a boolean or null")


def present_int(payload: dict, key: str, current: int | None) -> int | None:
    if key not in payload:
        return current
    value = payload[key]
    if value is None or value == "":
        return None
    try:
        return int(value)
    except (TypeError, ValueError) as exc:
        raise ShapeError(f"{key} must be an integer") from exc


def iter_academic_years(payload: dict) -> list[dict]:
    grouped = payload.get("academic_years")
    if not isinstance(grouped, dict):
        raise ShapeError("academic_years must be an object keyed by program")
    rows: list[dict] = []
    for program_code, block in grouped.items():
        years = block.get("academic_years") if isinstance(block, dict) else block
        if not isinstance(years, list):
            raise ShapeError(f"academic years for {program_code} must be a list")
        for year in years:
            if not isinstance(year, dict) or "id" not in year:
                raise ShapeError("academic year missing id")
            terms = year.get("academic_terms") or []
            if not isinstance(terms, list):
                raise ShapeError("academic_terms must be a list")
            rows.append({"program_code": str(program_code), "year": year, "terms": terms})
    return rows


def iter_subjects(payload: dict, program_code: str | None = None) -> list[dict]:
    subjects = payload.get("subjects")
    rows: list[dict] = []
    if isinstance(subjects, list):
        for subject in subjects:
            if not isinstance(subject, dict) or "id" not in subject:
                raise ShapeError("subject missing id")
            code = str(subject.get("program_code") or program_code or "")
            if not code:
                raise ShapeError("subject missing program_code")
            rows.append({"program_code": code, "subject": subject})
        return rows
    if isinstance(subjects, dict):
        for code, block in subjects.items():
            items = block.get("subjects") if isinstance(block, dict) else block
            if not isinstance(items, list):
                raise ShapeError("grouped subjects must be a list")
            for subject in items:
                if not isinstance(subject, dict) or "id" not in subject:
                    raise ShapeError("subject missing id")
                rows.append({"program_code": str(code), "subject": subject})
        return rows
    raise ShapeError("subjects collection has an unexpected shape")


def teacher_refs_from_class(payload: dict) -> list[dict] | None:
    """None means the payload did not say who teaches the class."""
    if "teachers" not in payload and "teacher_ids" not in payload:
        return None
    refs: list[dict] = []
    if "teacher_ids" in payload:
        raw_ids = payload.get("teacher_ids") or []
        if not isinstance(raw_ids, list):
            raise ShapeError("teacher_ids must be a list")
        for item in raw_ids:
            refs.append({"teacher_mb_id": string_id(item), "show_on_reports": None})
    teachers = payload.get("teachers")
    if teachers is None and "teachers" in payload:
        return refs
    if teachers is None:
        return refs
    if not isinstance(teachers, list):
        raise ShapeError("teachers must be a list")
    for teacher in teachers:
        if isinstance(teacher, dict):
            teacher_id = teacher.get("id", teacher.get("teacher_id"))
            show = teacher.get("show_on_reports")
            if show is not None and not isinstance(show, bool):
                raise ShapeError("show_on_reports must be a boolean")
            refs.append({"teacher_mb_id": string_id(teacher_id), "show_on_reports": show})
        else:
            refs.append({"teacher_mb_id": string_id(teacher), "show_on_reports": None})
    return refs


def student_ids_from_membership(payload: dict) -> list[tuple[str, str | None]]:
    levels: dict[str, str | None] = {}
    found = False
    if "student_ids" in payload:
        found = True
        raw_ids = payload.get("student_ids") or []
        if not isinstance(raw_ids, list):
            raise ShapeError("student_ids must be a list")
        for item in raw_ids:
            levels[string_id(item)] = None
    students = payload.get("students")
    if isinstance(students, list):
        found = True
        for student in students:
            if isinstance(student, dict):
                sid = string_id(student.get("id", student.get("student_id")))
                level = student.get("level")
                levels[sid] = str(level) if level else levels.get(sid)
            else:
                levels[string_id(student)] = levels.get(string_id(student))
    mapping = payload.get("student_levels")
    if mapping is None:
        mapping = payload.get("memberships")
    if mapping is None:
        mapping = payload.get("levels")
    if isinstance(mapping, list):
        found = True
        for item in mapping:
            if not isinstance(item, dict):
                continue
            sid = string_id(item.get("student_id", item.get("id")))
            level = item.get("level")
            levels[sid] = str(level) if level else levels.get(sid)
    elif isinstance(mapping, dict):
        found = True
        for sid, level in mapping.items():
            levels[str(sid)] = str(level) if level else levels.get(str(sid))
    if not found:
        raise ShapeError("membership response did not include students")
    return [(sid, level) for sid, level in levels.items()]


def parse_class_attendance(payload: dict, *, class_mb_id: str, business_date: date) -> list[AttendanceDraft]:
    if "students" not in payload:
        raise ShapeError("class attendance response missing students")
    students = payload.get("students")
    if students is None:
        students = []
    if not isinstance(students, list):
        raise ShapeError("students must be a list")
    drafts: list[AttendanceDraft] = []
    for student in students:
        if not isinstance(student, dict) or "id" not in student:
            raise ShapeError("attendance student missing id")
        attendance = student.get("attendance", {})
        if attendance in (None, {}):
            continue
        if not isinstance(attendance, dict):
            raise ShapeError("attendance must be an object keyed by period")
        for period, info in attendance.items():
            if not isinstance(info, dict):
                raise ShapeError("period attendance must be an object")
            source = attendance_status_text(info.get("status") if "status" in info else None)
            if source is None:
                continue
            drafts.append(
                AttendanceDraft(
                    attendance_type="class",
                    student_mb_id=string_id(student.get("id")),
                    business_date=business_date,
                    class_mb_id=class_mb_id,
                    year_group_mb_id=None,
                    period=str(period),
                    source_status=str(source) if isinstance(source, str) else None,
                    standard_status=standardize_attendance(source),
                    category=category_name(info.get("category")),
                    note=info.get("note") if isinstance(info.get("note"), str) else None,
                    source_record_id=str(info["id"]) if info.get("id") is not None else None,
                )
            )
    return drafts


def parse_homeroom_attendance(payload: dict, *, year_group_mb_id: str, business_date: date) -> list[AttendanceDraft]:
    if "students" not in payload:
        raise ShapeError("homeroom attendance response missing students")
    students = payload.get("students") or []
    if not isinstance(students, list):
        raise ShapeError("students must be a list")
    drafts: list[AttendanceDraft] = []
    for student in students:
        if not isinstance(student, dict) or "id" not in student:
            raise ShapeError("homeroom student missing id")
        info = _homeroom_info(student)
        source = attendance_status_text(info.get("status") if "status" in info else None)
        if source is None:
            continue
        drafts.append(
            AttendanceDraft(
                attendance_type="homeroom",
                student_mb_id=string_id(student.get("id")),
                business_date=business_date,
                class_mb_id=None,
                year_group_mb_id=year_group_mb_id,
                period="homeroom",
                source_status=str(source) if isinstance(source, str) else None,
                standard_status=standardize_attendance(source),
                category=category_name(info.get("category")),
                note=info.get("note") if isinstance(info.get("note"), str) else None,
                source_record_id=str(info["attendance_id"]) if info.get("attendance_id") is not None else (
                    str(student["attendance_id"]) if student.get("attendance_id") is not None else None
                ),
            )
        )
    return drafts


def parse_behavior_notes(payload: dict) -> list[BehaviorNoteDraft]:
    if "behavior_notes" not in payload:
        raise ShapeError("behavior notes response missing behavior_notes")
    rows = payload.get("behavior_notes") or []
    if not isinstance(rows, list):
        raise ShapeError("behavior_notes must be a list")
    drafts: list[BehaviorNoteDraft] = []
    for item in rows:
        if not isinstance(item, dict) or "id" not in item:
            raise ShapeError("behavior note missing id")
        drafts.append(
            BehaviorNoteDraft(
                mb_id=string_id(item.get("id")),
                student_id=str(item["student_id"]) if item.get("student_id") not in (None, "") else None,
                email=item.get("email") if isinstance(item.get("email"), str) else None,
                first_name=item.get("first_name") if isinstance(item.get("first_name"), str) else None,
                last_name=item.get("last_name") if isinstance(item.get("last_name"), str) else None,
                grade=item.get("grade") if isinstance(item.get("grade"), str) else None,
                incident_time=parse_timestamp(item.get("incident_time")),
                behavior_type=item.get("behavior_type") if isinstance(item.get("behavior_type"), str) else None,
                notes=item.get("notes") if isinstance(item.get("notes"), str) else None,
                next_step=item.get("next_step") if isinstance(item.get("next_step"), str) else None,
                next_step_date=parse_date(item.get("next_step_date")),
                reported_by=item.get("reported_by") if isinstance(item.get("reported_by"), str) else None,
                homeroom_advisor=item.get("homeroom_advisor") if isinstance(item.get("homeroom_advisor"), str) else None,
                author_id=str(item["author_id"]) if item.get("author_id") not in (None, "") else None,
                visible_to_parents=item.get("visible_to_parents") if isinstance(item.get("visible_to_parents"), bool) else None,
                visible_to_students=item.get("visible_to_students") if isinstance(item.get("visible_to_students"), bool) else None,
                source_created_at=parse_timestamp(item.get("created_at")),
                source_updated_at=parse_timestamp(item.get("updated_at")),
            )
        )
    return drafts


def _homeroom_info(student: dict) -> dict:
    """Live homeroom rows nest status under attendance. Older payloads keep it on the student."""
    attendance = student.get("attendance")
    if isinstance(attendance, dict) and any(key in attendance for key in ("status", "note", "category")):
        return attendance
    return student


def parse_school_calendar(payload: dict) -> dict:
    """School days are the dates listed on the calendar. Nothing else is added.

    Live responses put the calendar under a top-level calendar object. A day may
    be only {"date": "..."}; rotation_day is optional.
    """
    body = _calendar_body(payload)
    if "dates" not in body:
        raise ShapeError("calendar response missing dates")
    raw_dates = body.get("dates")
    if not isinstance(raw_dates, list):
        raise ShapeError("calendar dates must be a list")
    days: dict[date, str | None] = {}
    for item in raw_dates:
        if not isinstance(item, dict) or "date" not in item:
            raise ShapeError("calendar date entry missing date")
        parsed = parse_date(item.get("date"))
        if parsed is None:
            raise ShapeError("calendar date is not a date")
        rotation = item.get("rotation_day")
        days[parsed] = None if rotation in (None, "") else str(rotation)
    days_off = body.get("days_off")
    if days_off is not None and not isinstance(days_off, list):
        raise ShapeError("days_off must be a list")
    return {
        "start_date": parse_date(body.get("start_date")),
        "end_date": parse_date(body.get("end_date")),
        "calendar_type": body.get("calendar_type") if isinstance(body.get("calendar_type"), str) else None,
        "rotation_cycle": _optional_int(body.get("rotation_cycle")),
        "ignore_holidays": _optional_bool(body.get("ignore_holidays")),
        "days_off": days_off,
        "days": [{"date": day, "rotation_day": rotation} for day, rotation in sorted(days.items())],
    }


def _calendar_body(payload: dict) -> dict:
    if not isinstance(payload, dict):
        raise ShapeError("calendar response missing dates")
    nested = payload.get("calendar")
    if isinstance(nested, dict):
        return nested
    return payload


def _optional_int(value: Any) -> int | None:
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        raise ShapeError("rotation_cycle must be an integer")
    try:
        return int(value)
    except (TypeError, ValueError) as exc:
        raise ShapeError("rotation_cycle must be an integer") from exc


def _optional_bool(value: Any) -> bool | None:
    if isinstance(value, bool):
        return value
    if value in (0, 1):
        return bool(value)
    return None


def advisor_rows(payload: dict) -> list[tuple[str, str]]:
    """Return (teacher_mb_id, role). Unrecognized shapes raise so callers can record a quality issue."""
    if "advisors" not in payload and not any(key in payload for key in ("homeroom", "cas", "ee", "tok")):
        rows: list[tuple[str, str]] = []
        for key, value in payload.items():
            if isinstance(value, list):
                for item in value:
                    teacher_id = item.get("id") if isinstance(item, dict) else item
                    role = item.get("role") if isinstance(item, dict) else key
                    if teacher_id is not None:
                        rows.append((string_id(teacher_id), str(role or key)))
            elif isinstance(value, dict) and "id" in value:
                rows.append((string_id(value["id"]), str(value.get("role") or key)))
        return rows
    advisors = payload.get("advisors")
    rows = []
    if isinstance(advisors, list):
        seen: set[tuple[str, str]] = set()
        for item in advisors:
            if not isinstance(item, dict):
                raise ShapeError("advisor entry must be an object")
            teacher_id = string_id(item.get("id", item.get("teacher_id")))
            roles = item.get("roles")
            written = False
            if isinstance(roles, list):
                for role in roles:
                    if role is None or role == "":
                        continue
                    written = True
                    key = (teacher_id, str(role))
                    if key not in seen:
                        seen.add(key)
                        rows.append(key)
            if not written:
                key = (teacher_id, str(item.get("role") or "advisor"))
                if key not in seen:
                    seen.add(key)
                    rows.append(key)
        return rows
    if isinstance(advisors, dict):
        for role, items in advisors.items():
            if not isinstance(items, list):
                raise ShapeError("advisor role must list teachers")
            for item in items:
                teacher_id = item.get("id") if isinstance(item, dict) else item
                rows.append((string_id(teacher_id), str(role)))
        return rows
    raise ShapeError("advisors payload has an unexpected shape")
