"""Sleep / HRV status / stress / body battery / workout heart-rate detail:
parsing Garmin's raw JSON, the recovery flags, and the tools that show it."""

from datetime import date, timedelta

import pytest

import jim.mcp_server as m
import jim.tools.garmin as garmin_mod
from jim.tools import history
from jim.tools import wellness as w

TODAY = date(2026, 12, 9)

STATS = {"averageStressLevel": 38, "maxStressLevel": 91, "bodyBatteryMostRecentValue": 54,
         "bodyBatteryHighestValue": 88, "bodyBatteryLowestValue": 21, "totalSteps": 8123,
         "moderateIntensityMinutes": 20, "vigorousIntensityMinutes": 15,
         "activeKilocalories": 512, "averageSpo2": 95, "avgWakingRespirationValue": 14.2}
SLEEP = {"restlessMomentsCount": 41, "dailySleepDTO": {
    "sleepTimeSeconds": 25200, "deepSleepSeconds": 4800, "lightSleepSeconds": 14400,
    "remSleepSeconds": 6000, "awakeSleepSeconds": 900, "awakeCount": 2,
    "avgSleepStress": 17.5, "averageRespirationValue": 13.9,
    "sleepScores": {"overall": {"value": 81, "qualifierKey": "GOOD"}}}}
HRV = {"hrvSummary": {"lastNightAvg": 62, "weeklyAvg": 60, "status": "BALANCED",
                      "baseline": {"balancedLow": 55, "balancedUpper": 72}}}


def test_daily_detail_parses_every_field():
    d = w.parse_daily_detail(STATS, SLEEP, HRV)
    assert d["sleep_score"] == 81 and d["sleep_quality"] == "good"
    assert (d["deep_min"], d["light_min"], d["rem_min"], d["awake_min"]) == (80, 240, 100, 15)
    assert d["hrv_status"] == "BALANCED" and d["hrv_baseline_low"] == 55
    assert d["body_battery_now"] == 54 and d["stress_avg"] == 38 and d["steps"] == 8123
    assert d["intensity_min_vigorous"] == 15 and d["restless_moments"] == 41


def test_missing_data_is_absent_not_zero():
    d = w.parse_daily_detail({"averageStressLevel": -1}, {}, {})
    assert d == {}


def test_activity_detail():
    raw = {"averageHR": 128.4, "maxHR": 151, "aerobicTrainingEffect": 2.83,
           "anaerobicTrainingEffect": 0.4, "trainingEffectLabel": "AEROBIC_BASE",
           "hrTimeInZone_1": 120, "hrTimeInZone_2": 1080, "hrTimeInZone_3": 540,
           "distance": 4210.0, "calories": 320}
    d = w.parse_activity_detail(raw)
    assert d["avg_hr"] == 128 and d["aerobic_te"] == 2.8 and d["te_label"] == "aerobic_base"
    assert d["zone_minutes"] == [2, 18, 9, None, None] and d["distance_km"] == 4.21
    assert w.activity_text(d) == (
        " · avg HR 128, max 151, TE 2.8 aerobic / 0.4 anaerobic, zones 2/18/9/0/0 min, 4.21 km")


def test_strength_activity_without_hr_has_empty_detail():
    assert w.parse_activity_detail({"calories": None}) == {}


@pytest.mark.parametrize("today,recent,expected", [
    ({"sleep_score": 44}, [], "poor sleep: score 44"),
    ({"sleep_score": 62}, [{"sleep_score": 85}] * 3, "well under your recent 85"),
    ({"hrv_status": "LOW"}, [], "HRV status low"),
    ({"hrv_status": "UNBALANCED"}, [], "HRV status unbalanced"),
    ({"hrv": 48, "hrv_baseline_low": 55, "hrv_status": "BALANCED"}, [], "under your usual 55"),
    ({"body_battery_now": 22}, [], "body battery is 22"),
    ({"stress_avg": 61}, [], "high stress"),
    ({"deep_min": 18, "sleep_hours": 7}, [], "only 18 min deep sleep"),
])
def test_recovery_flags(today, recent, expected):
    assert any(expected in f for f in w.recovery_flags(today, recent))


def test_a_good_night_raises_nothing():
    assert w.recovery_flags(w.parse_daily_detail(STATS, SLEEP, HRV) | {"hrv": 62}, []) == []


def test_only_serious_flags_hold_increases():
    assert w.is_serious(["poor sleep: score 40"])
    assert w.is_serious(["HRV status low (below your normal range)"])
    assert not w.is_serious(["high stress today (average 55)"])


def test_recovery_summary():
    nights = [{"sleep_hours": 7.0, "sleep_score": 80, "hrv_status": "BALANCED", "steps": 9000},
              {"sleep_hours": 6.0, "sleep_score": 60, "hrv_status": "UNBALANCED", "steps": 7000,
               "intensity_min_moderate": 10, "intensity_min_vigorous": 5}]
    s = w.recovery_summary(nights)
    assert s["sleep_hours_avg"] == 6.5 and s["sleep_score_avg"] == 70
    assert s["hrv_status_latest"] == "unbalanced" and s["hrv_nights_off_normal"] == 1
    assert s["intensity_minutes"] == 20 and s["steps_avg"] == 8000


# --- sync stores it ------------------------------------------------------------------


class _Api:
    def get_activities_by_date(self, a, b):
        return [{"activityId": 1, "activityType": {"typeKey": "walking"}, "duration": 1800,
                 "averageHR": 101, "hrTimeInZone_2": 1500, "directWorkoutRpe": 30}]

    def get_stats(self, d):
        return STATS

    def get_sleep_data(self, d):
        return SLEEP

    def get_hrv_data(self, d):
        return HRV


def test_sync_keeps_the_new_detail(monkeypatch):
    monkeypatch.setattr(garmin_mod, "client", lambda uid: _Api())
    today = garmin_mod.get_garmin_today(1, TODAY)
    assert today.detail["sleep_score"] == 81 and today.hrv == 62
    assert today.activities[0].detail["zone_minutes"][1] == 25
    assert '"detail"' in today.model_dump_json()  # lands in garmin_daily.raw


# --- tools ------------------------------------------------------------------------------


@pytest.fixture
def user(monkeypatch):
    monkeypatch.setattr(m, "_current_user_id", lambda: 7)
    monkeypatch.setattr(m, "_user_today", lambda uid: TODAY)
    monkeypatch.setattr(m, "_ensure_history", lambda uid: None)
    monkeypatch.setattr(m.db, "kv_set", lambda *a: None)


def _rows():
    good = w.parse_daily_detail(STATS, SLEEP, HRV) | {"hrv": 62, "sleep_hours": 7.0}
    bad = {"sleep_score": 41, "sleep_hours": 5.1, "hrv": 47, "hrv_status": "LOW",
           "body_battery_now": 24, "stress_avg": 44, "steps": 2100}
    return ([{"day": TODAY - timedelta(days=i), **good} for i in (3, 2, 1)]
            + [{"day": TODAY, **bad}])


def test_sleep_and_recovery_refreshes_and_flags(monkeypatch, user):
    from jim.jobs import nightly

    synced = []
    monkeypatch.setattr(nightly, "sync_today", lambda uid: synced.append(uid))
    monkeypatch.setattr(history, "daily_detail_between", lambda u, s, e: _rows())
    out = getattr(m.get_sleep_and_recovery, "fn", m.get_sleep_and_recovery)(days=3)
    assert synced == [7]
    assert out["right_now"]["body_battery_now"] == 24 and out["right_now"]["steps"] == 2100
    assert len(out["nights"]) == 4 and "steps" not in out["nights"][0]
    assert out["averages"]["sleep_score_avg"] == 81  # the 3 nights before today
    assert any("HRV status low" in f for f in out["flags"])


def test_sleep_and_recovery_says_when_refresh_failed(monkeypatch, user):
    from jim.jobs import nightly

    def boom(uid):
        raise RuntimeError("garmin down")

    monkeypatch.setattr(nightly, "sync_today", boom)
    monkeypatch.setattr(history, "daily_detail_between", lambda u, s, e: _rows())
    out = getattr(m.get_sleep_and_recovery, "fn", m.get_sleep_and_recovery)()
    assert "last sync" in out["right_now"]["note"]


class _FitApi:
    def get_max_metrics(self, d):
        return [{"generic": {"calendarDate": d, "vo2MaxPreciseValue": 44.6 if d > "2026-10"
                             else 42.1}}]

    def get_fitnessage_data(self, d):
        return {"fitnessAge": 29.4, "chronologicalAge": 31}

    def get_body_composition(self, a, b):
        return {"dateWeightList": [{"calendarDate": "2026-12-01", "weight": 74500.0,
                                    "bodyFat": 18.2}]}

    def get_weekly_intensity_minutes(self, a, b):
        return [{"calendarDate": "2026-11-30", "moderateValue": 90, "vigorousValue": 40,
                 "weeklyGoal": 150}]


def test_fitness_trends(monkeypatch, user):
    monkeypatch.setattr(garmin_mod, "client", lambda uid: _FitApi())
    monkeypatch.setattr(history, "daily_detail_between", lambda u, s, e: [
        {"day": date(2026, 11, 3), "resting_hr": 56}, {"day": date(2026, 12, 3), "resting_hr": 52}])
    out = getattr(m.get_fitness_trends, "fn", m.get_fitness_trends)(days=90)
    assert out["vo2max_now"]["vo2max"] == 44.6 and out["vo2max_at_start"]["vo2max"] == 42.1
    assert out["fitness_age"] == {"fitness_age": 29.4, "chronological_age": 31}
    assert out["weigh_ins"] == [{"date": "2026-12-01", "weight_kg": 74.5, "body_fat_pct": 18.2}]
    assert out["weekly_intensity_minutes"][0]["total"] == 170
    assert out["resting_hr_by_month"] == [{"month": "2026-11", "avg": 56.0},
                                          {"month": "2026-12", "avg": 52.0}]


def test_fitness_trends_survives_a_missing_piece(monkeypatch, user):
    class NoScale(_FitApi):
        def get_body_composition(self, a, b):
            raise RuntimeError("no data")

    monkeypatch.setattr(garmin_mod, "client", lambda uid: NoScale())
    monkeypatch.setattr(history, "daily_detail_between", lambda u, s, e: [])
    out = getattr(m.get_fitness_trends, "fn", m.get_fitness_trends)()
    assert "unavailable" in out["weigh_ins"] and out["vo2max_now"]["vo2max"] == 44.6
