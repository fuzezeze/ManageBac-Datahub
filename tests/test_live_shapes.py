import json
from datetime import date

from hub.connector import ManageBacClient, count_payload_records
from hub.fixtures import resolve_fixture
from hub.normalize import (
    advisor_rows,
    category_name,
    derive_person_status,
    iter_subjects,
    parse_behavior_notes,
    parse_class_attendance,
    parse_homeroom_attendance,
    parse_school_calendar,
    redact_stored_payload,
    standardize_attendance,
    student_ids_from_membership,
)


def test_grouped_subjects_and_flat_subjects_both_parse():
    grouped = iter_subjects({"subjects": {"diploma": [{"id": 1, "name": "English"}], "ps": [{"id": 2, "name": "Science"}]}})
    assert {(row["program_code"], row["subject"]["id"]) for row in grouped} == {("diploma", 1), ("ps", 2)}
    listed = iter_subjects({"subjects": [{"id": 3, "name": "Math", "program_code": "myp"}]})
    assert listed[0]["program_code"] == "myp"


def test_student_levels_override_ids_and_old_membership_lists_still_work():
    live = student_ids_from_membership({"student_ids": [1, 2], "student_levels": {"1": "HL", "2": "SL"}})
    assert dict(live) == {"1": "HL", "2": "SL"}
    legacy = student_ids_from_membership({"student_ids": [1], "memberships": [{"student_id": 1, "level": "SL"}]})
    assert legacy == [("1", "SL")]


def test_advisor_roles_array_and_single_role():
    rows = advisor_rows({"advisors": [{"id": 9, "roles": ["homeroom", "cas", "homeroom"]}, {"id": 8, "role": "EE"}]})
    assert rows == [("9", "homeroom"), ("9", "cas"), ("8", "EE")]


def test_homeroom_reads_nested_attendance_and_keeps_flat_payloads():
    nested = parse_homeroom_attendance(
        {"students": [{"id": 1, "attendance": {"status": "Early Leave", "note": "left", "category": {"status": 1}}}]},
        year_group_mb_id="501",
        business_date=date(2026, 11, 12),
    )
    assert nested[0].source_status == "Early Leave"
    assert nested[0].standard_status == "early_leave"
    assert nested[0].category is None
    assert nested[0].note == "left"
    flat = parse_homeroom_attendance(
        {"students": [{"id": 2, "status": "Late", "category": "In class"}]},
        year_group_mb_id="501",
        business_date=date(2026, 11, 12),
    )
    assert flat[0].standard_status == "late"
    assert flat[0].category == "In class"


def test_exit_dates_set_status_without_replacing_an_explicit_status():
    assert derive_person_status(None, True, withdrawn_on="2025-02-18") == "withdrawn"
    assert derive_person_status(None, False, graduated_on=date(2026, 7, 15)) == "graduated"
    assert derive_person_status("enrolled", False, withdrawn_on="2025-02-18") == "enrolled"
    assert derive_person_status(None, False) == "active"
    assert standardize_attendance("Sick Leave(Excused)") == "excused"
    assert standardize_attendance("Sick Leave") == "excused"
    assert standardize_attendance("Casual Leave (Excused)") == "excused"
    assert standardize_attendance("AM Absent") == "absent"
    assert standardize_attendance("Fieldtrip") == "field_trip"
    assert standardize_attendance("Left-early") == "unknown"
    assert category_name({"status": 1}) is None
    assert category_name("In class") == "In class"


def test_behavior_notes_keep_reporter_text_and_visibility():
    drafts = parse_behavior_notes(
        {
            "behavior_notes": [
                {
                    "id": 9,
                    "student_id": "S001",
                    "notes": "Helped a classmate during lab.",
                    "behavior_type": "Positive",
                    "incident_time": "2026-11-10T09:15:00+08:00",
                    "author_id": 11,
                    "visible_to_parents": True,
                    "visible_to_students": False,
                }
            ]
        }
    )
    assert drafts[0].mb_id == "9"
    assert drafts[0].student_id == "S001"
    assert drafts[0].notes == "Helped a classmate during lab."
    assert drafts[0].author_id == "11"
    assert drafts[0].visible_to_parents is True
    assert drafts[0].incident_time is not None


def test_blank_attendance_is_skipped_and_calendar_days_are_only_the_listed_dates():
    homeroom = parse_homeroom_attendance(
        {
            "students": [
                {"id": 1, "attendance": {"status": "", "note": "blank"}},
                {"id": 2, "attendance": {"status": "Casual Leave (Excused)", "category": {"status": 3}}},
            ]
        },
        year_group_mb_id="501",
        business_date=date(2026, 12, 2),
    )
    assert [row.student_mb_id for row in homeroom] == ["2"]
    assert homeroom[0].standard_status == "excused"
    assert homeroom[0].category is None
    periods = parse_class_attendance(
        {"students": [{"id": 1, "attendance": {"1": {"status": ""}, "2": {"status": "Fieldtrip", "category": {"status": 12}}}}]},
        class_mb_id="801",
        business_date=date(2026, 12, 2),
    )
    assert [(row.period, row.standard_status) for row in periods] == [("2", "field_trip")]
    parsed = parse_school_calendar(
        {
            "start_date": "2026-08-15",
            "end_date": "2026-08-21",
            "calendar_type": "rotation",
            "rotation_cycle": "5",
            "ignore_holidays": 0,
            "days_off": ["2026-08-15"],
            "dates": [
                {"date": "2026-08-17", "rotation_day": 1},
                {"date": "2026-08-18", "rotation_day": 2},
            ],
        }
    )
    assert [day["date"] for day in parsed["days"]] == [date(2026, 8, 17), date(2026, 8, 18)]
    assert parsed["rotation_cycle"] == 5
    assert parsed["ignore_holidays"] is False
    assert date(2026, 8, 15) not in {day["date"] for day in parsed["days"]}
    live = parse_school_calendar(
        {
            "calendar": {
                "start_date": "2024-08-01",
                "end_date": "2025-06-30",
                "calendar_type": "regular",
                "dates": [{"date": "2024-08-14"}, {"date": "2024-08-15", "rotation_day": 2}],
            }
        }
    )
    assert [(day["date"], day["rotation_day"]) for day in live["days"]] == [
        (date(2024, 8, 14), None),
        (date(2024, 8, 15), "2"),
    ]
    assert live["start_date"] == date(2024, 8, 1)
    assert count_payload_records({"calendar": {"dates": [{"date": "2024-08-14"}]}}) == 1


def test_nested_pages_report_a_record_count_and_private_fields_can_be_removed():
    def resolver(path, params):
        return 200, json.dumps(resolve_fixture(path, params))

    client = ManageBacClient(__import__("hub.config", fromlist=["get_settings"]).get_settings(), resolver=resolver)
    years = client.get_page("school/academic-years")
    assert years.record_count == 1
    subjects = client.get_page("school/subjects")
    assert subjects.record_count == 2
    members = client.get_page("classes/801/students")
    assert members.record_count == 2
    advisors = client.get_page("year-groups/501/advisors")
    assert advisors.record_count == 3
    attendance = {
        "students": [
            {"id": 1, "attendance": {"1": {"status": "Present"}, "2": {"status": ""}}},
            {"id": 2, "attendance": {"status": "Present"}},
        ]
    }
    assert count_payload_records(attendance) == 2
    homeroom = {"students": [{"id": 1, "attendance": {"status": ""}}, {"id": 2, "attendance": {"status": "Late"}}]}
    assert count_payload_records(homeroom) == 1
    payload = {"students": [{"id": 1, "first_name": "Ada", "national_id": "NID", "languages": ["en"]}]}
    cleaned, body = redact_stored_payload("/v2p3/students", payload, json.dumps(payload))
    assert "national_id" not in body
    assert cleaned["students"][0]["first_name"] == "Ada"
    notes = {"behavior_notes": [{"id": 1, "notes": "Kept", "preferred_name": "Secret"}]}
    _cleaned, note_body = redact_stored_payload("/v2p3/behavior/notes", notes, json.dumps(notes))
    assert "preferred_name" not in note_body
    assert "Kept" in note_body
