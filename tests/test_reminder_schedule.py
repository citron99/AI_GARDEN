from datetime import UTC, datetime

from app.services.reminder_schedule_service import next_occurrence


def test_next_occurrence_falls_back_to_utc_for_unknown_timezone():
    due = datetime(2026, 3, 31, 9, 30, tzinfo=UTC)
    assert next_occurrence(due, "daily", "Mars/Olympus_Mons") == datetime(
        2026, 4, 1, 9, 30, tzinfo=UTC
    )


def test_next_occurrence_keeps_local_wall_clock_across_dst():
    # 28.03.2026 ещё зимнее время (UTC+2), 29.03 — уже летнее (UTC+3).
    due = datetime(2026, 3, 28, 9, 0, tzinfo=UTC)
    assert next_occurrence(due, "daily", "Europe/Riga") == datetime(2026, 3, 29, 8, 0, tzinfo=UTC)
