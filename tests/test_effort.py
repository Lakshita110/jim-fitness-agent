"""Post-workout RPE / feel / notes the athlete logs on the watch, pulled in
at sync and shown wherever activities are."""

from datetime import date

import pytest

from jim.tools import garmin
from jim.tools.history import effort_text


@pytest.mark.parametrize("raw,expected", [
    ({"directWorkoutRpe": 70, "directWorkoutFeel": 75}, (7, "strong")),
    ({"directWorkoutRpe": 100, "directWorkoutFeel": 0}, (10, "very_weak")),
    ({"directWorkoutFeel": 50}, (None, "normal")),
    ({}, (None, None)),
])
def test_parse_effort(raw, expected):
    assert garmin.parse_effort(raw) == expected


class _Api:
    def __init__(self, listed):
        self.listed, self.detail_calls = listed, []

    def get_activities_by_date(self, a, b):
        return self.listed

    def get_activity(self, aid):
        self.detail_calls.append(aid)
        return {"summaryDTO": {"directWorkoutRpe": 80, "directWorkoutFeel": 25}}

    def get_stats(self, d):
        return {}

    def get_sleep_data(self, d):
        return {}

    def get_hrv_data(self, d):
        return {}


def _today(monkeypatch, api):
    monkeypatch.setattr(garmin, "client", lambda uid: api)
    return garmin.get_garmin_today(1, date(2026, 12, 7)).activities


def test_effort_and_notes_come_from_the_list_when_present(monkeypatch):
    api = _Api([{"activityId": 5, "activityType": {"typeKey": "strength_training"},
                 "duration": 3600, "directWorkoutRpe": 60, "directWorkoutFeel": 100,
                 "description": " left knee fine "}])
    (a,) = _today(monkeypatch, api)
    assert (a.rpe, a.feel, a.notes) == (6, "very_strong", "left knee fine")
    assert api.detail_calls == []


def test_effort_falls_back_to_the_activity_detail(monkeypatch):
    api = _Api([{"activityId": 5, "activityType": {"typeKey": "strength_training"},
                 "duration": 3600}])
    (a,) = _today(monkeypatch, api)
    assert (a.rpe, a.feel) == (8, "weak") and api.detail_calls == [5]


def test_effort_text():
    assert effort_text({"rpe": 7, "feel": "very_strong", "notes": "easy"}) == (
        ' — RPE 7, felt very strong, "easy"')
    assert effort_text({"rpe": None, "feel": None, "notes": None}) == ""
