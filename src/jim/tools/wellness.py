"""Sleep, HRV status, stress, body battery and per-workout heart-rate detail.

Pure parsers over Garmin's raw JSON (no network, no DB) plus the summaries
and recovery flags built from them. `tools.garmin.get_garmin_today` stores
the parsed daily detail in garmin_daily.raw and the activity detail in
garmin_activities.summary, so nothing here needs a migration.

Field names are Garmin's own (undocumented, read with .get so a missing one
is just None): stats -> averageStressLevel, bodyBatteryMostRecentValue,
moderate/vigorousIntensityMinutes...; sleep -> dailySleepDTO with
deep/light/rem/awakeSleepSeconds and sleepScores.overall; hrv -> hrvSummary
with status (BALANCED / UNBALANCED / LOW / POOR) and the athlete's own
baseline band; activities -> averageHR, aerobicTrainingEffect,
hrTimeInZone_1..5."""

from __future__ import annotations

from statistics import mean
from typing import Any


def _num(value: Any, ndigits: int | None = None) -> float | int | None:
    if value is None or value == "":
        return None
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    if ndigits is None:
        return int(round(f))
    return round(f, ndigits)


def _minutes(seconds: Any) -> int | None:
    s = _num(seconds, 1)
    return int(round(s / 60)) if s is not None else None


def parse_daily_detail(
    stats: dict[str, Any], sleep: dict[str, Any], hrv: dict[str, Any],
) -> dict[str, Any]:
    """One day's recovery + everyday-load detail, None where Garmin has none."""
    dto = sleep.get("dailySleepDTO") or {}
    scores = dto.get("sleepScores") or {}
    overall = scores.get("overall") or {}
    summary = hrv.get("hrvSummary") or {}
    baseline = summary.get("baseline") or {}
    detail = {
        # sleep
        "sleep_score": _num(overall.get("value")),
        "sleep_quality": (overall.get("qualifierKey") or "").lower() or None,
        "deep_min": _minutes(dto.get("deepSleepSeconds")),
        "light_min": _minutes(dto.get("lightSleepSeconds")),
        "rem_min": _minutes(dto.get("remSleepSeconds")),
        "awake_min": _minutes(dto.get("awakeSleepSeconds")),
        "awakenings": _num(dto.get("awakeCount")),
        "restless_moments": _num(sleep.get("restlessMomentsCount")),
        "sleep_stress": _num(dto.get("avgSleepStress"), 1),
        "sleep_respiration": _num(dto.get("averageRespirationValue"), 1),
        # hrv vs the athlete's own normal
        "hrv_status": (summary.get("status") or "").upper() or None,
        "hrv_weekly_avg": _num(summary.get("weeklyAvg")),
        "hrv_baseline_low": _num(baseline.get("balancedLow")),
        "hrv_baseline_high": _num(baseline.get("balancedUpper")),
        # the day itself
        "stress_avg": _num(stats.get("averageStressLevel")),
        "stress_max": _num(stats.get("maxStressLevel")),
        "body_battery_now": _num(stats.get("bodyBatteryMostRecentValue")),
        "body_battery_high": _num(stats.get("bodyBatteryHighestValue")),
        "body_battery_low": _num(stats.get("bodyBatteryLowestValue")),
        "steps": _num(stats.get("totalSteps")),
        "intensity_min_moderate": _num(stats.get("moderateIntensityMinutes")),
        "intensity_min_vigorous": _num(stats.get("vigorousIntensityMinutes")),
        "active_kcal": _num(stats.get("activeKilocalories")),
        "spo2_avg": _num(stats.get("averageSpo2")),
        "respiration_waking": _num(stats.get("avgWakingRespirationValue"), 1),
        "floors": _num(stats.get("floorsAscended")),
    }
    # stress values of -1/-2 mean "not enough data" in Garmin's encoding
    for key in ("stress_avg", "stress_max", "sleep_stress"):
        if detail[key] is not None and detail[key] < 0:
            detail[key] = None
    return {k: v for k, v in detail.items() if v is not None}


def parse_activity_detail(raw: dict[str, Any]) -> dict[str, Any]:
    """Heart rate, training effect and time in zones for one activity."""
    zones = [_minutes(raw.get(f"hrTimeInZone_{i}")) for i in range(1, 6)]
    detail = {
        "avg_hr": _num(raw.get("averageHR")),
        "max_hr": _num(raw.get("maxHR")),
        "aerobic_te": _num(raw.get("aerobicTrainingEffect"), 1),
        "anaerobic_te": _num(raw.get("anaerobicTrainingEffect"), 1),
        "te_label": (raw.get("trainingEffectLabel") or "").lower() or None,
        "calories": _num(raw.get("calories")),
        "distance_km": round(meters / 1000, 2) if (meters := _num(raw.get("distance"), 1))
        else None,
        "zone_minutes": zones if any(z for z in zones) else None,
    }
    return {k: v for k, v in detail.items() if v is not None}


def activity_text(a: dict[str, Any]) -> str:
    """ " · avg HR 128, max 151, TE 2.8 aerobic, zones 2/18/9/0/0 min" """
    bits = []
    if a.get("avg_hr"):
        bits.append(f"avg HR {a['avg_hr']}" + (f", max {a['max_hr']}" if a.get("max_hr") else ""))
    if a.get("aerobic_te"):
        bits.append(f"TE {a['aerobic_te']} aerobic / {a.get('anaerobic_te', 0)} anaerobic")
    if a.get("zone_minutes"):
        bits.append("zones " + "/".join(str(z or 0) for z in a["zone_minutes"]) + " min")
    if a.get("distance_km"):
        bits.append(f"{a['distance_km']} km")
    return f" · {', '.join(bits)}" if bits else ""


# --- flags + summaries -----------------------------------------------------------------


def recovery_flags(today: dict[str, Any], recent: list[dict[str, Any]]) -> list[str]:
    """Plain-language reasons to go easier today, each with its number.
    `today` is last night's/today's detail (plus hrv/sleep_hours), `recent`
    the previous nights' details for a personal comparison."""
    flags: list[str] = []
    score = today.get("sleep_score")
    if score is not None and score < 50:
        flags.append(f"poor sleep: score {score}")
    elif score is not None:
        past = [r["sleep_score"] for r in recent if r.get("sleep_score") is not None]
        if len(past) >= 3 and score < mean(past) - 15:
            flags.append(f"sleep score {score} is well under your recent {mean(past):.0f}")
    deep = today.get("deep_min")
    if deep is not None and today.get("sleep_hours") and today["sleep_hours"] >= 5 and deep < 30:
        flags.append(f"only {deep} min deep sleep")
    status = today.get("hrv_status")
    if status in ("LOW", "POOR"):
        flags.append(f"HRV status {status.lower()} (below your normal range)")
    elif status == "UNBALANCED":
        flags.append("HRV status unbalanced (outside your normal range)")
    hrv, lo = today.get("hrv"), today.get("hrv_baseline_low")
    if hrv and lo and hrv < lo and status not in ("LOW", "POOR", "UNBALANCED"):
        flags.append(f"last night's HRV {hrv:g} is under your usual {lo}+")
    bb = today.get("body_battery_now")
    if bb is not None and bb < 30:
        flags.append(f"body battery is {bb} right now")
    stress = today.get("stress_avg")
    if stress is not None and stress >= 50:
        flags.append(f"high stress today (average {stress})")
    return flags


def is_serious(flags: list[str]) -> bool:
    """Flags that should hold load increases on their own."""
    return any(f.startswith(("poor sleep", "HRV status low", "HRV status poor",
                             "body battery is")) for f in flags)


def _avg(rows: list[dict[str, Any]], key: str, nd: int = 0) -> float | None:
    vals = [r[key] for r in rows if r.get(key) is not None]
    if not vals:
        return None
    return round(mean(vals), nd) if nd else round(mean(vals))


def recovery_summary(nights: list[dict[str, Any]]) -> dict[str, Any]:
    """Averages over a run of days (oldest first) for the week overview."""
    statuses = [r["hrv_status"] for r in nights if r.get("hrv_status")]
    out = {
        "days": len(nights),
        "sleep_hours_avg": _avg(nights, "sleep_hours", 1),
        "sleep_score_avg": _avg(nights, "sleep_score"),
        "deep_min_avg": _avg(nights, "deep_min"),
        "rem_min_avg": _avg(nights, "rem_min"),
        "hrv_avg": _avg(nights, "hrv"),
        "hrv_status_latest": statuses[-1].lower() if statuses else None,
        "hrv_nights_off_normal": sum(s != "BALANCED" for s in statuses) if statuses else None,
        "resting_hr_avg": _avg(nights, "resting_hr"),
        "stress_avg": _avg(nights, "stress_avg"),
        "steps_avg": _avg(nights, "steps"),
        "intensity_minutes": sum(
            (r.get("intensity_min_moderate") or 0) + 2 * (r.get("intensity_min_vigorous") or 0)
            for r in nights
        ) or None,
    }
    return {k: v for k, v in out.items() if v is not None}
