from datetime import datetime
from zoneinfo import ZoneInfo

from app.services.schedule_rules import latest_fire, next_fire


ZONE = ZoneInfo("America/New_York")


def ts(*args, fold=0):
    return datetime(*args, tzinfo=ZONE, fold=fold).timestamp()


def test_weekly_dst_spring_skips_nonexistent_and_finds_next_week():
    rule = {"kind": "weekly", "weekdays": [7], "time": "02:30", "timezone": "America/New_York"}
    after = ts(2026, 3, 1, 3, 0)  # 2026-03-01T03:00:00-05:00
    assert next_fire(rule, after) == ts(2026, 3, 15, 2, 30)


def test_latest_fire_crosses_empty_dst_week_backwards():
    rule = {"kind": "weekly", "weekdays": [7], "time": "02:30", "timezone": "America/New_York"}
    assert latest_fire(rule, ts(2026, 3, 15, 3, 0)) == ts(2026, 3, 15, 2, 30)
    assert latest_fire(rule, ts(2026, 3, 14, 12, 0)) == ts(2026, 3, 1, 2, 30)


def test_weekly_dst_end_date_bounds_next_fire():
    rule = {"kind": "weekly", "weekdays": [7], "time": "02:30",
            "timezone": "America/New_York", "end_date": "2026-03-10"}
    assert next_fire(rule, ts(2026, 3, 1, 3, 0)) is None


def test_fall_repeated_wall_time_fires_only_once():
    rule = {"kind": "weekly", "weekdays": [7], "time": "01:30", "timezone": "America/New_York"}
    first = next_fire(rule, ts(2026, 10, 31, 12, 0))
    assert first == ts(2026, 11, 1, 1, 30, fold=0)
    second = next_fire(rule, first)
    assert second == ts(2026, 11, 8, 1, 30)
    assert second != first
