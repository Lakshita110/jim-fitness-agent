"""Rest steps and exercise-name matching.

Rest shape mirrors the athlete's hand-built Garmin workouts (read live from
"Full Body A"): a stepType-5 rest as the LAST step inside each repeat block,
ended by lap press or a timer."""

from datetime import date

import pytest

import jim.mcp_server as m
from jim.schemas import ExerciseStep, StructuredSession
from jim.tools.garmin import (
    _classify,
    build_strength_payload,
    is_rest_name,
    rest_seconds_in_name,
)
from jim.tools.planning import watch_outline


def _payload(*steps, kind="strength"):
    return build_strength_payload(StructuredSession(
        for_date=date(2026, 12, 8), kind=kind, title="t", steps=list(steps)))


def _top(payload):
    return payload["workoutSegments"][0]["workoutSteps"]


def _orders(steps):
    out = []
    for s in steps:
        out.append(s["stepOrder"])
        out += _orders(s.get("workoutSteps") or [])
    return out


# --- rests ------------------------------------------------------------------------


def test_rest_between_sets_sits_inside_the_repeat_block():
    (group,) = _top(_payload(ExerciseStep(exercise="Goblet squat", sets=3, reps=10, rest=90)))
    work, rest = group["workoutSteps"]
    assert group["numberOfIterations"] == 3 and work["exerciseName"] == "GOBLET_SQUAT"
    assert rest["stepType"]["stepTypeKey"] == "rest"
    assert rest["endCondition"]["conditionTypeKey"] == "time" and rest["endConditionValue"] == 90
    assert "exerciseName" not in rest


def test_tap_rest_is_press_to_continue():
    work, rest = _top(_payload(ExerciseStep(exercise="Plank", duration_sec=30, rest="tap")))
    assert rest["endCondition"] == {"conditionTypeId": 1, "conditionTypeKey": "lap.button"}
    assert rest["endConditionValue"] is None


def test_superset_rest_comes_once_per_round_at_the_end():
    (group,) = _top(_payload(
        ExerciseStep(exercise="Bench press", sets=3, reps=8, superset_group=1),
        ExerciseStep(exercise="Dumbbell row", sets=3, reps=10, superset_group=1, rest=120),
    ))
    kinds = [s["stepType"]["stepTypeKey"] for s in group["workoutSteps"]]
    assert kinds == ["interval", "interval", "rest"]
    assert group["workoutSteps"][-1]["endConditionValue"] == 120


def test_step_orders_stay_unique_and_sequential_with_rests():
    p = _payload(
        ExerciseStep(exercise="Goblet squat", sets=3, reps=10, rest=60),
        ExerciseStep(exercise="Row", sets=1, reps=10, rest="tap"),
        ExerciseStep(exercise="Bench press", sets=3, reps=8, superset_group=1),
        ExerciseStep(exercise="Face pull", sets=3, reps=12, superset_group=1, rest=90),
    )
    orders = _orders(_top(p))
    assert orders == list(range(1, len(orders) + 1))


def test_a_step_named_rest_becomes_a_real_rest():
    """Claude writing {"exercise": "Rest 90s"} used to put a 90s WORK
    interval called "Rest" on the watch."""
    (rest,) = _top(_payload(ExerciseStep(exercise="Rest 90s")))
    assert rest["stepType"]["stepTypeKey"] == "rest" and rest["endConditionValue"] == 90
    (rest,) = _top(_payload(ExerciseStep(exercise="Rest", duration_sec=45)))
    assert rest["endConditionValue"] == 45
    (rest,) = _top(_payload(ExerciseStep(exercise="Rest")))
    assert rest["endCondition"]["conditionTypeKey"] == "lap.button"


@pytest.mark.parametrize("name,ok", [
    ("Rest", True), ("rest 2 min", True), ("Rest between sets", True), ("Break", True),
    ("Rest-pause curls", False), ("Recovery jog", False), ("Restorative yoga", False),
])
def test_rest_names(name, ok):
    assert is_rest_name(name) is ok


def test_rest_seconds_in_name():
    assert rest_seconds_in_name("Rest 90s") == 90
    assert rest_seconds_in_name("Rest 2 min") == 120
    assert rest_seconds_in_name("Rest 1:30") == 90
    assert rest_seconds_in_name("Rest") is None


def test_a_step_with_no_target_ends_on_lap_press_not_a_made_up_timer():
    (step,) = _top(_payload(ExerciseStep(exercise="Foam roll", role="warmup"), kind="mobility"))
    assert step["endCondition"]["conditionTypeKey"] == "lap.button"


def test_rest_validation():
    with pytest.raises(m.ToolError, match="rest must be"):
        m._to_steps([m.StepIn(exercise="Squat", reps=5, rest=2)], "strength")
    (s,) = m._to_steps([m.StepIn(exercise="Squat", reps=5, rest="tap")], "strength")
    assert s.rest == "tap"


def test_outline_reads_like_the_watch():
    lines = watch_outline(_payload(
        ExerciseStep(exercise="Goblet squat", sets=3, reps=10, weight_kg=20, rest=90),
        ExerciseStep(exercise="Plank", duration_sec=40),
    ))
    assert lines == ["3× [GOBLET_SQUAT 10 reps @ 20 kg → rest 90s]", "PLANK 40s"]


# --- names ------------------------------------------------------------------------


@pytest.mark.parametrize("name,expected", [
    ("RDL", "ROMANIAN_DEADLIFT"),
    ("DB RDL", "ROMANIAN_DEADLIFT"),
    ("OHP", "OVERHEAD_BARBELL_PRESS"),
    ("BSS", "BARBELL_BULGARIAN_SPLIT_SQUAT"),
    ("Chin-ups", "CHIN_UP"),
    ("Pull-ups", "PULL_UP"),
    ("Push-ups", "PUSH_UP"),
    ("Skullcrushers", "LYING_EZ_BAR_TRICEPS_EXTENSION"),
    ("Tricep pushdown", "TRICEPS_PRESSDOWN"),
    ("Rope pushdown", "ROPE_PRESSDOWN"),
    ("Bird dog", "QUADRUPED_WITH_LEG_LIFT"),
    ("Pallof press", "CABLE_CORE_PRESS"),
    ("Rear delt fly", "KNEELING_REAR_FLYE"),
    ("Dumbbell flys", "DUMBBELL_FLYE"),
    ("Front squat", "BARBELL_FRONT_SQUAT"),
    ("Rowing machine", "INDOOR_ROW"),
    ("Assault bike", "ASSAULT_BIKE"),
    ("Elliptical", "ELLIPTICAL"),
    ("Treadmill walk", "TREADMILL"),
    ("Tibialis raise", "SEATED_DUMBBELL_TOE_RAISE"),
    ("GOBLET_SQUAT", "GOBLET_SQUAT"),  # an enum read back from Garmin passes through
])
def test_gym_shorthand_resolves(name, expected):
    (_, exercise), score = _classify(name)
    assert exercise == expected and score >= 0.85


def test_heel_walks_are_not_the_running_walk():
    assert _classify("Heel walks")[0] == ("CALF_RAISE", None)


def test_ski_erg_is_not_the_rower():
    assert _classify("Ski erg")[0] == ("CARDIO", None)


def test_the_athletes_own_logged_name_wins_a_close_call():
    """Same movement, same name across workouts, so history lines up."""
    assert _classify("Hip thrust")[0][1] == "BARBELL_HIP_THRUST_WITH_BENCH"
    known = frozenset({"BARBELL_HIP_THRUST_ON_FLOOR"})
    assert _classify("Hip thrust", known)[0][1] == "BARBELL_HIP_THRUST_ON_FLOOR"


# --- kinds ------------------------------------------------------------------------


@pytest.mark.parametrize("raw,kind", [
    ("weights", "strength"), ("PT", "mobility"), ("Tabata", "hiit"), ("EMOM", "hiit"),
    ("rowing", "conditioning"), ("Zone 2", "conditioning"), ("spin", "cycling"),
    ("trail run", "running"), ("lap swim", "swimming"), ("rest day", "rest"),
])
def test_everyday_session_names_map_to_a_kind(raw, kind):
    assert m._normalize_kind(raw) == kind
