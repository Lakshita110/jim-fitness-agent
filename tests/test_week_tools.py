"""preview_workout, plan_week, reschedule_workout, get_lift_trends.
Garmin, DB and the semantic resolver are faked."""

from datetime import date, timedelta

import pytest

import jim.mcp_server as m
import jim.tools.garmin as garmin_mod
from jim.schemas import ExerciseStep, StructuredSession, WorkoutRef
from jim.tools import history, memory
from jim.tools import planning as p

TODAY = date(2026, 12, 7)  # a Monday


def _fn(tool):
    return getattr(tool, "fn", tool)


@pytest.fixture(autouse=True)
def _user(monkeypatch):
    monkeypatch.setattr(m, "_current_user_id", lambda: 7)
    monkeypatch.setattr(m, "_user_today", lambda uid: TODAY)
    monkeypatch.setattr(m, "_ensure_history", lambda uid: None)
    monkeypatch.setattr(garmin_mod, "_known", lambda uid: frozenset())
    import jim.tools.exercise_match as em
    monkeypatch.setattr(em, "semantic_resolver", lambda uid: (lambda names: {}))
    for name in ("record_plan", "update_plan", "cancel_plans"):
        monkeypatch.setattr(memory, name, lambda *a, **k: None)


def _legs(day, title="Legs"):
    return m.SessionIn(for_date=day, title=title, kind="strength", steps=[
        m.StepIn(exercise="Goblet squat", sets=4, reps=10, rest=90),
        m.StepIn(exercise="Leg press", sets=3, reps=12, rest=90),
    ])


# --- preview ------------------------------------------------------------------------


def test_preview_shows_the_watch_and_flags_doubtful_names():
    out = _fn(m.preview_workout)(title="A", kind="strength", steps=[
        m.StepIn(exercise="RDL", sets=3, reps=8, rest=120),
        m.StepIn(exercise="Hip airplane", reps=5),
    ])
    assert out["on_watch"][0] == "3× [ROMANIAN_DEADLIFT 8 reps → rest 120s]"
    conf = {x["name"]: x["confidence"] for x in out["matches"]}
    assert conf == {"RDL": "confident", "Hip airplane": "none"}
    assert any("Hip airplane" in w for w in out["warnings"])


# --- plan_week ------------------------------------------------------------------------


def test_dry_run_writes_nothing_and_flags_back_to_back_legs(monkeypatch):
    monkeypatch.setattr(garmin_mod, "get_scheduled_workouts", lambda u, s, e: [
        {"date": date(2026, 12, 9), "title": "PT Day", "workout_id": "1"}])
    monkeypatch.setattr(garmin_mod, "create_garmin_workout",
                        lambda *a: pytest.fail("dry run must not write"))
    out = _fn(m.plan_week)(sessions=[_legs("2026-12-08"), _legs("2026-12-09", "Legs 2")])
    assert out["dry_run"] is True and len(out["sessions"]) == 2
    assert out["sets_per_muscle_group"] == {"legs": 14}
    text = " | ".join(out["warnings"])
    assert "back-to-back" in text and "PT Day" in text


def test_push_is_all_or_nothing(monkeypatch):
    monkeypatch.setattr(garmin_mod, "get_scheduled_workouts", lambda u, s, e: [])
    ids = iter(["101", "102"])
    monkeypatch.setattr(garmin_mod, "create_garmin_workout",
                        lambda u, s: WorkoutRef(workout_id=next(ids)))
    deleted = []
    monkeypatch.setattr(garmin_mod, "delete_garmin_workout", lambda u, w: deleted.append(w))

    def schedule(u, wid, day):
        if wid == "102":
            raise RuntimeError("calendar down")

    monkeypatch.setattr(garmin_mod, "schedule_workout", schedule)
    with pytest.raises(m.ToolError, match="rolled back the 2"):
        _fn(m.plan_week)(sessions=[_legs("2026-12-08"), _legs("2026-12-10")], dry_run=False)
    assert deleted == ["101", "102"]


def test_push_creates_and_schedules_each(monkeypatch):
    monkeypatch.setattr(garmin_mod, "get_scheduled_workouts", lambda u, s, e: [])
    ids = iter(["101", "102"])
    monkeypatch.setattr(garmin_mod, "create_garmin_workout",
                        lambda u, s: WorkoutRef(workout_id=next(ids)))
    scheduled = []
    monkeypatch.setattr(garmin_mod, "schedule_workout",
                        lambda u, w, d: scheduled.append((w, d)))
    out = _fn(m.plan_week)(sessions=[_legs("2026-12-08"), _legs("2026-12-10")], dry_run=False)
    assert scheduled == [("101", date(2026, 12, 8)), ("102", date(2026, 12, 10))]
    assert out["created"][0]["title"] == "Jim · Legs"


def test_past_dates_are_refused():
    with pytest.raises(m.ToolError, match="in the past"):
        _fn(m.plan_week)(sessions=[_legs("2026-12-01")])


def test_weekly_volume_cap_warns():
    s = [StructuredSession(for_date=TODAY + timedelta(days=d), kind="strength", title=str(d),
                           steps=[ExerciseStep(exercise="BENCH_PRESS", sets=8, reps=8)])
         for d in (0, 2, 4)]
    _, warnings = p.check_week(s, {}, TODAY, lambda n: n)
    assert any("24 push sets" in w for w in warnings)


# --- reschedule ---------------------------------------------------------------------------


def test_reschedule_moves_the_workout(monkeypatch):
    monkeypatch.setattr(garmin_mod, "clear_schedule",
                        lambda u, d, w: [{"workout_id": w, "title": "Full Body A"}])
    moved = []
    monkeypatch.setattr(garmin_mod, "schedule_workout", lambda u, w, d: moved.append((w, d)))
    monkeypatch.setattr(garmin_mod, "get_garmin_workout_detail", lambda u, w: {})
    out = _fn(m.reschedule_workout)(workout_id="55", from_date="2026-12-08",
                                    to_date="2026-12-09")
    assert moved == [("55", date(2026, 12, 9))] and out["title"] == "Full Body A"


def test_reschedule_puts_it_back_if_the_new_day_fails(monkeypatch):
    monkeypatch.setattr(garmin_mod, "clear_schedule",
                        lambda u, d, w: [{"workout_id": w, "title": "A"}])
    calls = []

    def schedule(u, w, d):
        calls.append(d)
        if d == date(2026, 12, 9):
            raise RuntimeError("nope")

    monkeypatch.setattr(garmin_mod, "schedule_workout", schedule)
    with pytest.raises(m.ToolError, match="back on 2026-12-08"):
        _fn(m.reschedule_workout)(workout_id="55", from_date="2026-12-08",
                                  to_date="2026-12-09")
    assert calls == [date(2026, 12, 9), date(2026, 12, 8)]


def test_reschedule_refuses_when_not_on_that_day(monkeypatch):
    monkeypatch.setattr(garmin_mod, "clear_schedule", lambda u, d, w: [])
    with pytest.raises(m.ToolError, match="isn't on the calendar"):
        _fn(m.reschedule_workout)(workout_id="55", from_date="2026-12-08",
                                  to_date="2026-12-09")


# --- trends ---------------------------------------------------------------------------------


def _sets(day, name, weight, reps):
    return [{"day": day, "exercise_name": name, "category": None, "reps": r,
             "weight_kg": weight, "duration_sec": None} for r in reps]


def test_lift_trends_reports_e1rm_change_in_the_athletes_unit(monkeypatch):
    rows = (_sets(TODAY - timedelta(weeks=10), "NEUTRAL_GRIP_DUMBBELL_BENCH_PRESS", 4.56,
                  [10, 10])  # 10 lb
            + _sets(TODAY - timedelta(days=3), "NEUTRAL_GRIP_DUMBBELL_BENCH_PRESS", 5.69,
                    [12, 12])  # 12.5 lb
            + _sets(TODAY - timedelta(days=3), "ARM_CIRCLES", None, [10])
            + _sets(TODAY - timedelta(days=3), "UNKNOWN", 40.0, [10]))
    monkeypatch.setattr(history, "exercise_sets_since", lambda u, s: rows)
    assert [t["exercise"] for t in _fn(m.get_lift_trends)()] == [
        "NEUTRAL_GRIP_DUMBBELL_BENCH_PRESS"]  # no warm-up drills, no UNKNOWN
    (bench,) = _fn(m.get_lift_trends)(exercise="bench")
    assert bench["unit"] == "lb"
    assert bench["best_set"] == {"date": "2026-12-04", "load": "12.5 lb", "reps": 12}
    assert bench["est_1rm_change"] == "+31%"  # 6.08 -> 7.97 kg e1RM
    assert [b["sessions"] for b in bench["by_4_weeks"]] == [1, 0, 1]


def test_lift_trends_says_when_nothing_matches(monkeypatch):
    monkeypatch.setattr(history, "exercise_sets_since", lambda u, s: [])
    with pytest.raises(m.ToolError, match="no logged sets"):
        _fn(m.get_lift_trends)(exercise="snatch")
