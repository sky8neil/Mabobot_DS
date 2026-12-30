import json
from datetime import datetime
from zoneinfo import ZoneInfo

from app.services.schedule_rules import latest_fire, next_fire
from app.services.scheduled_tasks import ScheduledTaskService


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


def test_daily_end_date_admits_last_run_once_and_completes(tmp_path):
    zone = ZoneInfo("Asia/Shanghai")

    def shanghai(hour):
        return datetime(2026, 3, 10, hour, 0, tzinfo=zone).timestamp()

    now = [shanghai(9)]
    service = ScheduledTaskService(tmp_path / "scheduled_tasks.sqlite3",
                                   directory=lambda **_: {"enabled": True, "name": "chat", "blocked_names": []},
                                   clock=lambda: now[0])
    rule = {"kind": "daily", "time": "09:00", "timezone": "Asia/Shanghai",
            "start_date": "2026-03-01", "end_date": "2026-03-10"}
    definition = {"id": "T-dst", "title": "每日", "prompt": "执行", "schedule": rule,
                  "creator": "管理员", "chat_id": 1, "delivery_chat_id": 1,
                  "timeout_seconds": 600, "misfire_grace_seconds": 3600}
    with service.db(True) as db:
        db.execute("INSERT INTO scheduled_chat_permissions VALUES(1,1,1)")
        db.execute("INSERT INTO scheduled_tasks(id,chat_id,creator,status,version,next_run,definition,created,updated) "
                   "VALUES(?,?,?,?,?,?,?,?,?)",
                   ("T-dst", 1, "管理员", "active", 1, shanghai(9),
                    json.dumps(definition, ensure_ascii=False), now[0], now[0]))
    for hour in (9, 10, 11):
        now[0] = shanghai(hour)
        assert service.lease("owner")
        service.admit_due("owner")
    with service.db() as db:
        task = db.execute("SELECT status,next_run FROM scheduled_tasks WHERE id='T-dst'").fetchone()
        runs = db.execute("SELECT * FROM scheduled_runs WHERE task_id='T-dst'").fetchall()
    assert task["status"] == "completed"
    assert task["next_run"] is None
    assert len(runs) == 1
    assert runs[0]["status"] == "queued"
