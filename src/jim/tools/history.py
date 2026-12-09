"""`query_history` — deterministic features over the trailing window.

All computation is pure Python over plain dict rows so it unit-tests without a
database; `query_history` is the thin DB-backed wrapper the agent calls."""

import re
from collections import Counter
from datetime import date, timedelta
from typing import Any

from jim.schemas import HistoryFeatures, ReadinessRead
from jim.tools.wellness import activity_text

# Exercise-name stems -> coarse muscle group. Deliberately coarse: the balance
# feature only needs to expose "you haven't touched X in a while".
#
# Matched at a WORD BOUNDARY, prefix-style: "leg" hits LEG_EXTENSIONS and
# "legs", but "ab" must not hit c-AB-le — plain substring matching scored every
# CABLE_* movement as abs.
MUSCLE_GROUPS: dict[str, tuple[str, ...]] = {
    "legs": ("squat", "lunge", "leg", "deadlift", "hip", "calf", "glute", "step"),
    "push": ("bench", "press", "push", "dip", "tricep", "chest", "fly", "crossover"),
    "pull": ("row", "pull", "chin", "curl", "shrug", "lat pulldown"),
    "core": ("core", "plank", "ab", "carry", "crunch", "sit up", "situp"),
    "conditioning": ("run", "bike", "cycling", "swim", "cardio", "walk", "elliptical"),
}

_GROUP_RE: dict[str, re.Pattern[str]] = {
    group: re.compile(r"\b(?:" + "|".join(re.escape(n) for n in needles) + r")")
    for group, needles in MUSCLE_GROUPS.items()
}

# Garmin activity types are a known, finite vocabulary — map them explicitly.
# Substring guessing misreads them ("indoor_rowing" contains "row", which would
# score an erg session as back work).
ACTIVITY_GROUPS: dict[str, str] = {
    "cycling": "conditioning", "indoor_cycling": "conditioning",
    "running": "conditioning", "treadmill_running": "conditioning",
    "trail_running": "conditioning", "walking": "conditioning",
    "hiking": "conditioning", "indoor_cardio": "conditioning",
    "elliptical": "conditioning", "indoor_rowing": "conditioning",
    "stair_climbing": "conditioning", "swimming": "conditioning",
    "lap_swimming": "conditioning", "pickleball": "conditioning",
    "badminton": "conditioning", "tennis": "conditioning",
    "mobility": "mobility", "yoga": "mobility", "pilates": "mobility",
    "stretching": "mobility",
    # A strength session's type says nothing about what it trained; the muscles
    # live in its logged sets. Only used when no sets came back.
    "strength_training": "strength", "fitness_equipment": "strength",
}


def classify_muscle_group(name: str) -> str:
    """Coarse group for a single *exercise* name. Separator-insensitive, so
    "DUMBBELL_STEP_UP" and "step-up" land the same way."""
    lowered = re.sub(r"[^a-z0-9]+", " ", name.lower())
    for group, pattern in _GROUP_RE.items():
        if pattern.search(lowered):
            return group
    return "other"


def activity_groups(activity: dict[str, Any]) -> dict[str, float]:
    """How one activity's minutes split across muscle groups (fractions summing to 1).

    A strength session is logged as type "strength_training" with the real muscle
    information one level down in its sets, so a type-only read reports 20 leg
    sessions as "never trained legs" — dangerous on a knee-pain plan. When sets
    are present, split by them; otherwise fall back to the activity type."""
    exercises = activity.get("exercises") or []
    if exercises:
        counts = Counter(classify_muscle_group(name) for name in exercises)
        counts.pop("other", None)
        total = sum(counts.values())
        if total:
            return {group: n / total for group, n in counts.items()}

    type_ = str(activity.get("type") or "").strip().lower()
    return {ACTIVITY_GROUPS.get(type_) or classify_muscle_group(type_): 1.0}


def weekly_volume_min(activities: list[dict[str, Any]], as_of: date) -> float:
    """Total training minutes in the 7 days ending at `as_of` (inclusive)."""
    start = as_of - timedelta(days=6)
    return sum(
        float(a.get("duration_min") or 0)
        for a in activities
        if start <= a["day"] <= as_of
    )


def muscle_group_balance(activities: list[dict[str, Any]], as_of: date) -> dict[str, float]:
    """Fraction of the last 7 days' volume per muscle group. A mixed strength
    session splits its minutes across the groups its sets actually hit."""
    start = as_of - timedelta(days=6)
    totals: dict[str, float] = {}
    for a in activities:
        if not (start <= a["day"] <= as_of):
            continue
        minutes = float(a.get("duration_min") or 0)
        for group, share in activity_groups(a).items():
            totals[group] = totals.get(group, 0.0) + minutes * share
    grand = sum(totals.values())
    if grand == 0:
        return {}
    return {g: round(v / grand, 3) for g, v in totals.items()}


def days_since_legs(activities: list[dict[str, Any]], as_of: date) -> int | None:
    """Days since the last session containing *any* leg work."""
    leg_days = [
        a["day"]
        for a in activities
        if a["day"] <= as_of and activity_groups(a).get("legs", 0) > 0
    ]
    if not leg_days:
        return None
    return (as_of - max(leg_days)).days


def compute_features(
    as_of: date,
    window_days: int,
    activities: list[dict[str, Any]],
    daily: list[dict[str, Any]],
) -> HistoryFeatures:
    """Pure assembly of all deterministic features from pre-fetched rows."""
    # Garmin only reports Training Readiness on some devices — this athlete's
    # watch never does, so a readiness-only average is permanently None. Body
    # battery is the same 0-100 recovery read, and is always present.
    recovery = [
        d.get("readiness") if d.get("readiness") is not None else d.get("body_battery")
        for d in daily
    ]
    readiness = [r for r in recovery if r is not None]
    return HistoryFeatures(
        as_of=as_of,
        window_days=window_days,
        weekly_volume_min=weekly_volume_min(activities, as_of),
        muscle_group_balance=muscle_group_balance(activities, as_of),
        days_since_legs=days_since_legs(activities, as_of),
        avg_readiness=(sum(readiness) / len(readiness)) if readiness else None,
    )


def query_history(user_id: int, as_of: date, window_days: int = 28) -> HistoryFeatures:
    """DB-backed tool contract (PLAN.md §7). Fetches window rows, delegates to
    the pure functions above."""
    from jim.db import connect

    start = as_of - timedelta(days=window_days - 1)
    with connect() as conn:
        activities = conn.execute(
            "SELECT activity_id, day, type, duration_min FROM garmin_activities"
            " WHERE user_id = %s AND day BETWEEN %s AND %s",
            (user_id, start, as_of),
        ).fetchall()
        # The muscles a strength session trained live in its sets, not its type.
        sets = conn.execute(
            "SELECT activity_id, exercise_name, category FROM exercise_sets"
            " WHERE user_id = %s AND day BETWEEN %s AND %s",
            (user_id, start, as_of),
        ).fetchall()
        daily = conn.execute(
            "SELECT day, readiness, body_battery FROM garmin_daily"
            " WHERE user_id = %s AND day BETWEEN %s AND %s",
            (user_id, start, as_of),
        ).fetchall()

    by_activity: dict[str, list[str]] = {}
    for s in sets:
        name = s.get("exercise_name") or s.get("category")
        if name:
            by_activity.setdefault(s["activity_id"], []).append(name)
    for a in activities:
        a["exercises"] = by_activity.get(a["activity_id"], [])

    return compute_features(as_of, window_days, activities, daily)


# --- load & readiness (a planning verdict, not a dashboard) -----------------

# Readiness thresholds (Garmin Training Readiness / Body Battery, 0-100).
_R_LOW = 35  # below this: recovery is poor — rest/PT
_R_MEH = 50  # below this: don't add load

# ACWR bands: <0.8 room to build, 0.8-1.3 sweet spot, >1.5 injury-risk spike.
_ACWR_LOW = 0.8
_ACWR_HIGH = 1.5


def _acwr(
    activities: list[dict[str, Any]], as_of: date, key: str
) -> tuple[float, float, float | None]:
    """Acute (7d sum), chronic (28d sum / 4 = avg week), and their ratio for `key`."""
    acute_start = as_of - timedelta(days=6)
    chronic_start = as_of - timedelta(days=27)
    acute = sum(
        float(a.get(key) or 0) for a in activities if acute_start <= a["day"] <= as_of
    )
    chronic_total = sum(
        float(a.get(key) or 0) for a in activities if chronic_start <= a["day"] <= as_of
    )
    chronic = chronic_total / 4.0
    acwr = round(acute / chronic, 2) if chronic > 0 else None
    return acute, chronic, acwr


def compute_readiness(
    as_of: date,
    activities: list[dict[str, Any]],
    daily: list[dict[str, Any]],
) -> ReadinessRead:
    """Distil trailing load + today's recovery into one planning verdict. Pure.

    Prefers Garmin training-load for the ACWR; falls back to training minutes
    when load isn't populated (strength sessions often lack a load score).
    A poor recovery read pulls the verdict down regardless of the ratio."""
    a_load, c_load, acwr_load = _acwr(activities, as_of, "training_load")
    if c_load > 0:
        acute, chronic, acwr, basis = a_load, c_load, acwr_load, "load"
    else:
        acute, chronic, acwr = _acwr(activities, as_of, "duration_min")
        basis = "minutes" if chronic > 0 else "none"

    today = next((d for d in daily if d["day"] == as_of), None) or {}
    readiness = today.get("readiness")
    body_battery = today.get("body_battery")
    recovery = readiness if readiness is not None else body_battery

    status = "steady"
    if acwr is not None:
        if acwr > _ACWR_HIGH:
            status = "ease"
        elif acwr < _ACWR_LOW:
            status = "push"
    if recovery is not None:
        if recovery < _R_LOW:
            status = "rest" if status == "ease" else "ease"
        elif recovery < _R_MEH and status == "push":
            status = "steady"

    headline = {
        "push": "Clear to push",
        "steady": "Steady — hold your load",
        "ease": "Ease off today",
        "rest": "Recovery low — rest or PT",
    }[status]

    reasons = []
    if acwr is not None:
        reasons.append(f"7d {basis} {acute:.0f} vs avg week {chronic:.0f} (ACWR {acwr})")
    label = "readiness" if readiness is not None else "body battery"
    if recovery is not None:
        reasons.append(f"{label} {recovery}")
    detail = "; ".join(reasons) or "not enough recent data yet"

    return ReadinessRead(
        as_of=as_of,
        acute_load=round(acute, 1),
        chronic_load=round(chronic, 1),
        acwr=acwr,
        basis=basis,
        readiness=readiness,
        body_battery=body_battery,
        hrv=today.get("hrv"),
        sleep_hours=today.get("sleep_hours"),
        status=status,
        headline=headline,
        detail=detail,
    )


def readiness_read(user_id: int, as_of: date) -> ReadinessRead:
    """DB-backed load + readiness verdict for the coach and UI badge."""
    from jim.db import connect

    start = as_of - timedelta(days=27)
    with connect() as conn:
        activities = conn.execute(
            "SELECT day, duration_min, training_load FROM garmin_activities"
            " WHERE user_id = %s AND day BETWEEN %s AND %s",
            (user_id, start, as_of),
        ).fetchall()
        daily = conn.execute(
            "SELECT day, readiness, body_battery, hrv, sleep_hours FROM garmin_daily"
            " WHERE user_id = %s AND day BETWEEN %s AND %s",
            (user_id, start, as_of),
        ).fetchall()
    return compute_readiness(as_of, activities, daily)


# --- exercise-level performance history (progression memory) ----------------


def summarize_exercise_history(rows: list[dict[str, Any]], max_sessions: int = 5) -> str:
    """Compact per-exercise performance text from exercise_sets rows.

    Pure. Rows: {day, category, exercise_name, reps, weight_kg}. Groups by
    exercise (name, falling back to category), then by day; each day renders
    as "N sets x rep-range @ max-weight". Newest sessions first."""
    by_exercise: dict[str, dict[date, list[dict[str, Any]]]] = {}
    for r in rows:
        label = r.get("exercise_name") or r.get("category") or "UNKNOWN"
        by_exercise.setdefault(label, {}).setdefault(r["day"], []).append(r)

    lines: list[str] = []
    for label in sorted(by_exercise):
        days = sorted(by_exercise[label], reverse=True)[:max_sessions]
        sessions = []
        for d in days:
            sets = by_exercise[label][d]
            reps = [s["reps"] for s in sets if s.get("reps")]
            weights = [s["weight_kg"] for s in sets if s.get("weight_kg")]
            rep_txt = (
                f"{min(reps)}-{max(reps)}" if reps and min(reps) != max(reps)
                else (str(reps[0]) if reps else "?")
            )
            weight_txt = f" @ {max(weights):g}kg" if weights else ""
            sessions.append(f"{d.isoformat()}: {len(sets)}x{rep_txt}{weight_txt}")
        lines.append(f"{label}: " + "; ".join(sessions))
    return "\n".join(lines) if lines else "(no logged sets found)"


def exercise_history(user_id: int, exercise: str, days: int = 180) -> str:
    """How the athlete actually performed a movement recently (DB-backed tool).

    Fuzzy match: "goblet squat" hits GOBLET_SQUAT via name/category ILIKE."""
    from jim.db import connect

    needle = "%" + "%".join(exercise.strip().upper().split()) + "%"
    since = date.today() - timedelta(days=days)
    with connect() as conn:
        rows = conn.execute(
            "SELECT day, category, exercise_name, reps, weight_kg FROM exercise_sets"
            " WHERE user_id = %s AND day >= %s"
            " AND (exercise_name ILIKE %s OR category ILIKE %s) ORDER BY day DESC",
            (user_id, since, needle, needle),
        ).fetchall()
    return summarize_exercise_history(rows)


def daily_detail_between(user_id: int, start: date, end: date) -> list[dict[str, Any]]:
    """Per-day recovery rows in [start, end], oldest first: the core columns
    plus everything tools.wellness.parse_daily_detail stored in raw.detail."""
    from jim.db import connect

    with connect() as conn:
        rows = conn.execute(
            "SELECT day, hrv, sleep_hours, body_battery, readiness, resting_hr,"
            " raw->'detail' AS detail FROM garmin_daily"
            " WHERE user_id = %s AND day BETWEEN %s AND %s ORDER BY day",
            (user_id, start, end),
        ).fetchall()
    out = []
    for r in rows:
        row = {k: v for k, v in r.items() if k != "detail" and v is not None}
        row.update(r.get("detail") or {})
        out.append(row)
    return out


def effort_text(a: dict[str, Any]) -> str:
    """ " — RPE 8, felt strong, "left knee ok"" from what the watch logged."""
    bits = []
    if a.get("rpe"):
        bits.append(f"RPE {a['rpe']}")
    if a.get("feel"):
        bits.append(f"felt {a['feel'].replace('_', ' ')}")
    if a.get("notes"):
        bits.append(f'"{a["notes"]}"')
    return f" — {', '.join(bits)}" if bits else ""


def workout_history(user_id: int, days: int = 14) -> str:
    """Recent workouts + adherence (DB-backed tool for the coach)."""
    from jim.db import connect

    since = date.today() - timedelta(days=days)
    with connect() as conn:
        acts = conn.execute(
            "SELECT day, type, duration_min, (summary->>'rpe')::int AS rpe,"
            " summary->>'feel' AS feel, summary->>'notes' AS notes,"
            " summary->'detail' AS detail FROM garmin_activities"
            " WHERE user_id = %s AND day >= %s ORDER BY day DESC",
            (user_id, since),
        ).fetchall()
        outcomes = conn.execute(
            "SELECT s.for_date, s.plan->>'title' AS title, o.adhered, o.notes"
            " FROM suggestions s JOIN outcomes o ON o.suggestion_id = s.id"
            " WHERE s.user_id = %s AND s.for_date >= %s ORDER BY s.for_date DESC",
            (user_id, since),
        ).fetchall()
    lines = [
        f"{a['day']}: {a['type']} ({a['duration_min']:.0f} min){effort_text(a)}"
        f"{activity_text(a.get('detail') or {})}" for a in acts
    ] or ["(no activities recorded)"]
    if outcomes:
        lines.append("Plan adherence:")
        lines += [
            f"{o['for_date']}: {o['title']} — {'done' if o['adhered'] else 'missed'}"
            f" ({o['notes']})"
            for o in outcomes
        ]
    return "\n".join(lines)


def last_rotation_key(
    user_id: int, rotation: list[str], as_of: date, days: int = 30
) -> tuple[str | None, date | None]:
    """The most recent rotation template actually pushed, and when.

    This is what makes the playbook's `rotation` load-bearing: without it the
    model has to infer "which letter comes next" from workout titles in
    workout_history, which it may not even call. `template_key` is already
    persisted inside suggestions.plan by tools/memory.record_suggestion on
    every push — this just surfaces it.

    Keys no longer in `rotation` are skipped, so a template the athlete has
    since dropped can't pin the sequence. Returns (None, None) with no
    history, which the caller reads as "start at the top"."""
    if not rotation:
        return (None, None)
    from jim.db import connect

    since = as_of - timedelta(days=days)
    with connect() as conn:
        rows = conn.execute(
            "SELECT for_date, plan->>'template_key' AS template_key"
            " FROM suggestions WHERE user_id = %s AND for_date BETWEEN %s AND %s"
            " AND plan->>'template_key' IS NOT NULL"
            " ORDER BY for_date DESC",
            (user_id, since, as_of),
        ).fetchall()
    for row in rows:
        if row["template_key"] in rotation:
            return (row["template_key"], row["for_date"])
    return (None, None)


# --- week overview reads -------------------------------------------------------


def activities_between(user_id: int, start: date, end: date) -> list[dict[str, Any]]:
    """Recorded Garmin activities in [start, end] (DB, synced nightly and on
    live reads): day, activity_id, type, duration_min, and the athlete's own
    post-workout rpe/feel/notes from the watch when they logged them."""
    from jim.db import connect

    with connect() as conn:
        return list(conn.execute(
            "SELECT day, activity_id, type, duration_min,"
            " (summary->>'rpe')::int AS rpe, summary->>'feel' AS feel,"
            " summary->>'notes' AS notes, summary->'detail' AS detail FROM garmin_activities"
            " WHERE user_id = %s AND day BETWEEN %s AND %s ORDER BY day",
            (user_id, start, end),
        ).fetchall())


def exercise_sets_since(user_id: int, since: date) -> list[dict[str, Any]]:
    """Every logged strength set since `since`, for progression analysis."""
    from jim.db import connect

    with connect() as conn:
        return list(conn.execute(
            "SELECT day, category, exercise_name, reps, weight_kg, duration_sec"
            " FROM exercise_sets WHERE user_id = %s AND day >= %s ORDER BY day",
            (user_id, since),
        ).fetchall())


def known_exercise_names(user_id: int, days: int = 365) -> frozenset[str]:
    """Garmin exerciseNames this athlete has logged in the last `days` — the
    matcher prefers these, so one movement keeps one name across workouts."""
    from jim.db import connect

    with connect() as conn:
        rows = conn.execute(
            "SELECT DISTINCT exercise_name FROM exercise_sets"
            " WHERE user_id = %s AND day >= CURRENT_DATE - %s AND exercise_name IS NOT NULL",
            (user_id, days),
        ).fetchall()
    return frozenset(r["exercise_name"] for r in rows)
