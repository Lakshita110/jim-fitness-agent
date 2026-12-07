"""Read-only helpers behind preview_workout, plan_week and get_lift_trends.

Pure functions over plain data (built payloads, sessions, logged sets), so
every rule unit-tests offline. Nothing here talks to Garmin or the DB."""

from __future__ import annotations

from collections import defaultdict
from datetime import date, timedelta
from typing import Any

from jim.schemas import StructuredSession
from jim.tools.history import classify_muscle_group
from jim.tools.progression import detect_unit, is_drill, summarize_sessions, to_unit

# --- what the watch will show ----------------------------------------------------


def _end(step: dict[str, Any]) -> str:
    key = (step.get("endCondition") or {}).get("conditionTypeKey")
    value = step.get("endConditionValue")
    if key == "reps":
        return f"{value:g} reps"
    if key == "time":
        return f"{value:g}s"
    if key == "distance":
        return f"{value:g} m"
    if key == "heart.rate":
        return f"until HR {value:g}"
    return "until lap press"


def _line(step: dict[str, Any]) -> str:
    kind = (step.get("stepType") or {}).get("stepTypeKey")
    if kind == "rest":
        key = (step.get("endCondition") or {}).get("conditionTypeKey")
        return (f"rest {step['endConditionValue']:g}s" if key == "time"
                else "rest (tap to continue)")
    name = step.get("exerciseName") or step.get("description") or "?"
    parts = [name, _end(step)]
    if step.get("weightValue") is not None:
        parts.append(f"@ {step['weightValue']:g} kg")
    if kind not in (None, "interval"):
        parts.append(f"[{kind}]")
    if step.get("zoneNumber"):
        parts.append(f"zone {step['zoneNumber']}")
    return " ".join(parts)


def watch_outline(payload: dict[str, Any]) -> list[str]:
    """The built workout as the athlete will see it, one line per step,
    repeat blocks as "3× [ ... ]" — so a draft can be checked before it's
    written."""

    def walk(steps: list[dict[str, Any]]) -> list[str]:
        out = []
        for step in steps:
            if step.get("type") == "RepeatGroupDTO":
                inner = " → ".join(walk(step.get("workoutSteps") or []))
                out.append(f"{step.get('numberOfIterations')}× [{inner}]")
            else:
                out.append(_line(step))
        return out

    return [line for seg in payload.get("workoutSegments") or []
            for line in walk(seg.get("workoutSteps") or [])]


def match_warnings(matches: list[dict[str, Any]]) -> list[str]:
    out = []
    for m in matches:
        if m["confidence"] == "none":
            out.append(f"{m['name']!r} has no Garmin exercise match — it'll show as text only"
                       " and won't log as a known exercise")
        elif m["confidence"] == "guess":
            out.append(f"{m['name']!r} → {m['exerciseName'] or m['category']} is a guess"
                       f" (score {m['score']}) — rename it if that's the wrong movement")
    return out


# --- a week's draft ---------------------------------------------------------------

_HARD_SETS = 6       # this many sets of one group in a session counts as "hard"
_WEEKLY_SET_CAP = 20  # per muscle group; past this, recovery usually suffers


def group_sets(session: StructuredSession, key_for: Any) -> dict[str, int]:
    """Working sets per muscle group in one session. `key_for` maps a step's
    exercise name to the Garmin key used for grouping."""
    counts: dict[str, int] = defaultdict(int)
    if session.kind not in ("strength", "hiit"):
        return counts
    for step in session.steps:
        if step.self_paced_rest or step.role in ("warmup", "cooldown"):
            continue
        name = key_for(step.exercise) or step.exercise
        if is_drill(name):
            continue
        group = classify_muscle_group(name)
        if group != "other":
            counts[group] += max(step.sets, 1) * max(step.pyramid_rounds or 1, 1)
    return counts


def check_week(
    sessions: list[StructuredSession],
    already_on_calendar: dict[date, list[str]],
    today: date,
    key_for: Any,
) -> tuple[list[str], list[str]]:
    """(errors, warnings) for a multi-day draft. Errors block writing;
    warnings are for the athlete and Claude to weigh."""
    errors: list[str] = []
    warnings: list[str] = []
    days = sorted(s.for_date for s in sessions)
    for s in sessions:
        if s.for_date < today:
            errors.append(f"{s.title!r} is dated {s.for_date}, which is in the past")
    if days and (days[-1] - days[0]).days > 13:
        errors.append("the sessions span more than two weeks — plan one week at a time")

    by_day: dict[date, list[StructuredSession]] = defaultdict(list)
    for s in sessions:
        by_day[s.for_date].append(s)
    for day, items in sorted(by_day.items()):
        if len(items) > 1:
            warnings.append(f"{day}: {len(items)} sessions on one day "
                            f"({', '.join(i.title for i in items)})")
        if already_on_calendar.get(day):
            warnings.append(
                f"{day} already has {', '.join(already_on_calendar[day])} on the calendar —"
                " this adds alongside it; unschedule_day first if it's a replacement"
            )

    hard_days: dict[str, list[date]] = defaultdict(list)
    weekly: dict[str, int] = defaultdict(int)
    for s in sessions:
        for group, n in group_sets(s, key_for).items():
            weekly[group] += n
            if n >= _HARD_SETS:
                hard_days[group].append(s.for_date)
    for group, ds in hard_days.items():
        ds = sorted(set(ds))
        for a, b in zip(ds, ds[1:], strict=False):
            if (b - a).days == 1:
                warnings.append(f"{group} is trained hard on back-to-back days ({a}, {b}) —"
                                " leave 48h between hard sessions for the same muscles")
    for group, n in sorted(weekly.items()):
        if n > _WEEKLY_SET_CAP:
            warnings.append(f"{n} {group} sets across the week is a lot (over"
                            f" {_WEEKLY_SET_CAP}) — trim unless that's deliberate")
    return errors, warnings


def week_summary(sessions: list[StructuredSession], key_for: Any) -> dict[str, int]:
    total: dict[str, int] = defaultdict(int)
    for s in sessions:
        for group, n in group_sets(s, key_for).items():
            total[group] += n
    return dict(sorted(total.items()))


# --- lift trends ---------------------------------------------------------------------


def est_1rm(weight_kg: float, reps: int) -> float | None:
    """Epley. Only meaningful for 1-12 reps; past that it's endurance."""
    if not weight_kg or not reps or reps > 12:
        return None
    return weight_kg * (1 + reps / 30) if reps > 1 else weight_kg


def lift_trends(
    rows: list[dict[str, Any]],
    as_of: date,
    weeks: int = 12,
    only: set[str] | None = None,
) -> list[dict[str, Any]]:
    """Per lift over the last `weeks`: best set, estimated 1RM and its change
    (latest 4 weeks vs the earliest 4 in the window), and sessions/volume per
    4-week block. In the lift's current unit. Warm-up drills are skipped."""
    start = as_of - timedelta(weeks=weeks)
    rows = [r for r in rows if r["day"] >= start]
    out = []
    for name, sessions in summarize_sessions(rows).items():
        if is_drill(name) or name == "UNKNOWN" or (only is not None and name not in only):
            continue
        loaded = [s["top_kg"] for s in sessions if s["top_kg"]]
        unit = detect_unit(loaded[-1:]) if loaded else None

        def fmt(kg: float | None, u: str | None = unit) -> str | None:
            return f"{to_unit(kg, u):g} {u}" if kg and u else None

        sets = [r for r in rows if (r.get("exercise_name") or r.get("category")) == name]
        best = None
        for r in sets:
            e = est_1rm(float(r["weight_kg"] or 0), int(r["reps"] or 0))
            if e and (best is None or e > best[0]):
                best = (e, r)
        blocks = []
        for i in range(0, weeks, 4):
            hi = as_of - timedelta(weeks=i)
            lo = hi - timedelta(weeks=4)
            in_block = [r for r in sets if lo < r["day"] <= hi]
            ests = [e for r in in_block
                    if (e := est_1rm(float(r["weight_kg"] or 0), int(r["reps"] or 0)))]
            volume = sum(float(r["weight_kg"] or 0) * int(r["reps"] or 0) for r in in_block)
            blocks.append({
                "weeks_ago": f"{i}-{i + 4}",
                "sessions": len({r["day"] for r in in_block}),
                "best_est_1rm": fmt(max(ests)) if ests else None,
                "volume": fmt(volume) if volume else None,
                "best_reps": max((int(r["reps"] or 0) for r in in_block), default=0) or None,
                "_e": max(ests) if ests else None,
            })
        recent, oldest = blocks[0]["_e"], next(
            (b["_e"] for b in reversed(blocks) if b["_e"]), None)
        entry: dict[str, Any] = {
            "exercise": name,
            "unit": unit or "bodyweight",
            "sessions": len(sessions),
            "last_trained": sessions[-1]["day"].isoformat(),
            "by_4_weeks": [{k: v for k, v in b.items() if k != "_e"} for b in blocks],
        }
        if best:
            e, r = best
            entry["best_set"] = {"date": r["day"].isoformat(),
                                 "load": fmt(float(r["weight_kg"])), "reps": int(r["reps"])}
            entry["est_1rm"] = fmt(e)
        if recent and oldest and recent != oldest:
            entry["est_1rm_change"] = f"{(recent / oldest - 1) * 100:+.0f}%"
        out.append(entry)
    out.sort(key=lambda e: (-e["sessions"], e["exercise"]))
    return out
