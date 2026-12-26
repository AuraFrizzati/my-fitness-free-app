"""
Garmin Connect helper for reading daily calories, recovery, activity,
and menstrual cycle metrics using the unofficial `garminconnect` library.

Uses an in-memory cache (5 min for today) and token storage in /tmp
so page loads stay fast and avoid rate limits.
"""

import os
import time
from datetime import date, datetime, timezone
from typing import Any, Optional

from garminconnect import Garmin

CACHE_TTL_SECONDS = 300  # 5 minutes
TOKEN_DIR = "/tmp/garmin_tokens"

_cache: dict[str, tuple[float, dict[str, Any]]] = {}
_client: Optional[Garmin] = None


def _get_garmin_client() -> Optional[Garmin]:
    """Return an authenticated Garmin client using cached tokens when possible."""
    global _client
    email = os.getenv("GARMIN_EMAIL", "").strip()
    password = os.getenv("GARMIN_PASSWORD", "").strip()
    if not email or not password:
        return None

    if _client is not None:
        return _client

    os.makedirs(TOKEN_DIR, exist_ok=True)
    client = Garmin(email=email, password=password)
    try:
        client.login(TOKEN_DIR)
    except Exception:
        client = Garmin(email=email, password=password)
        client.login()
        client.garth.dump(TOKEN_DIR)

    _client = client
    return _client


def _safe_int(val: Any) -> Optional[int]:
    try:
        return int(round(float(val))) if val is not None else None
    except (TypeError, ValueError):
        return None


def _safe_float(val: Any, decimals: int = 2) -> Optional[float]:
    try:
        return round(float(val), decimals) if val is not None else None
    except (TypeError, ValueError):
        return None


def _extract_cycle_phase(day_summary: dict[str, Any]) -> Optional[str]:
    """Map Garmin's cycle phase labels/codes to clean human-readable names."""
    raw = day_summary.get("currentPhase") or day_summary.get("phase")
    if raw is None:
        return None
    mapping = {
        "1": "Menstrual",
        "2": "Follicular",
        "3": "Ovulation",
        "4": "Luteal",
        "MENSTRUAL": "Menstrual",
        "FOLLICULAR": "Follicular",
        "OVULATION": "Ovulation",
        "LUTEAL": "Luteal",
    }
    key = str(raw).strip().upper()
    return mapping.get(key, str(raw).strip().title())


def get_garmin_stats_for_date(
    target_date: date,
    force_refresh: bool = False,
) -> dict[str, Any]:
    """
    Fetch daily calories, recovery, activity, and women's health metrics
    for any given date. Safe to call from both FastAPI and backfill scripts.
    """
    iso = target_date.isoformat()
    now = time.time()

    if not force_refresh and iso in _cache:
        cached_at, cached_data = _cache[iso]
        if now - cached_at < CACHE_TTL_SECONDS:
            return cached_data

    result: dict[str, Any] = {
        "date": iso,
        "total_burned": None,
        "active_burned": None,
        "bmr_burned": None,
        "resting_hr": None,
        "sleep_hours": None,
        "sleep_score": None,
        "hrv_status": None,
        "body_battery": None,
        "steps": None,
        "running_distance_km": None,
        "cycle_day": None,
        "cycle_phase": None,
        "days_until_period": None,
        "vo2_max": None,
        "fitness_age": None,
        "hrv_score": None,
        "weight_kg": None,
        "bmi": None,
        "body_fat_pct": None,
        "muscle_mass_kg": None,
        "bone_mass_kg": None,
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }

    client = _get_garmin_client()
    if client is None:
        return result

    # 1. Core daily summary (calories, RHR, steps, body battery)
    try:
        stats = client.get_stats(iso) or {}
        result["total_burned"] = _safe_int(stats.get("totalKilocalories"))
        result["active_burned"] = _safe_int(stats.get("activeKilocalories"))
        result["bmr_burned"] = _safe_int(stats.get("bmrKilocalories"))
        result["resting_hr"] = _safe_int(stats.get("restingHeartRate"))
        result["steps"] = _safe_int(stats.get("totalSteps"))

        bb = stats.get("bodyBatteryMostRecentValue")
        if bb is None:
            bb = stats.get("bodyBatteryHighestValue")
        result["body_battery"] = _safe_int(bb)
    except Exception:
        pass

    # 2. Sleep duration & score
    try:
        sleep = client.get_sleep_data(iso) or {}
        daily_sleep = sleep.get("dailySleepDTO") or {}
        sleep_seconds = daily_sleep.get("sleepTimeSeconds")
        if sleep_seconds:
            result["sleep_hours"] = _safe_float(sleep_seconds / 3600.0, 2)
        score = (
            (daily_sleep.get("sleepScores") or {})
            .get("overall", {})
            .get("value")
        )
        result["sleep_score"] = _safe_int(score)
    except Exception:
        pass

    # 3. HRV status & score
    try:
        hrv = client.get_hrv_data(iso) or {}
        hrv_summary = hrv.get("hrvSummary") or {}
        status = hrv_summary.get("status")
        if status:
            result["hrv_status"] = str(status).strip().title()
        result["hrv_score"] = _safe_int(hrv_summary.get("lastNightAvg"))
    except Exception:
        pass

    # 4. Running distance (km) from activities logged on this date
    try:
        activities = client.get_activities_by_date(iso, iso, "running") or []
        total_meters = sum(
            float(act.get("distance") or 0.0)
            for act in activities
            if isinstance(act, dict)
        )
        result["running_distance_km"] = _safe_float(total_meters / 1000.0, 2)
    except Exception:
        pass

    # 5. Menstrual cycle tracking
    try:
        cycle = client.get_menstrual_data_for_date(iso) or {}
        day_summary = cycle.get("daySummary") or cycle
        result["cycle_day"] = _safe_int(day_summary.get("currentPhaseDay") or day_summary.get("dayInCycle"))
        result["cycle_phase"] = _extract_cycle_phase(day_summary)
        result["days_until_period"] = _safe_int(day_summary.get("daysUntilNextPeriod"))
    except Exception:
        pass

    # 6. VO2 Max
    try:
        max_metrics = client.get_max_metrics(iso)
        if isinstance(max_metrics, list):
            max_metrics = max_metrics[0] if max_metrics else {}
        if isinstance(max_metrics, dict):
            generic = max_metrics.get("generic") or max_metrics
            vo2 = generic.get("vo2MaxPreciseValue")
            if vo2 is None:
                vo2 = generic.get("vo2MaxValue")
            result["vo2_max"] = _safe_float(vo2, 1)
    except Exception:
        pass

    # 7. Fitness Age
    try:
        fa = client.get_fitnessage_data(iso) or {}
        if isinstance(fa, dict):
            result["fitness_age"] = _safe_float(fa.get("fitnessAge"), 1)
    except Exception:
        pass

    # 8. Body composition (weight, BMI, body fat %, skeletal muscle mass, bone mass)
    try:
        body = client.get_body_composition(iso, iso) or {}
        body_entry = body.get("totalAverage") or {}
        if not body_entry:
            weight_list = body.get("dateWeightList") or []
            if weight_list and isinstance(weight_list[0], dict):
                body_entry = weight_list[0]
        if isinstance(body_entry, dict) and body_entry:
            raw_weight = body_entry.get("weight")
            if raw_weight is not None:
                w = float(raw_weight)
                result["weight_kg"] = _safe_float(w / 1000.0 if w > 500 else w, 2)
            result["bmi"] = _safe_float(body_entry.get("bmi"), 2)
            result["body_fat_pct"] = _safe_float(body_entry.get("bodyFat"), 2)
            raw_muscle = body_entry.get("muscleMass")
            if raw_muscle is not None:
                m = float(raw_muscle)
                result["muscle_mass_kg"] = _safe_float(m / 1000.0 if m > 500 else m, 2)
            raw_bone = body_entry.get("boneMass")
            if raw_bone is not None:
                b = float(raw_bone)
                result["bone_mass_kg"] = _safe_float(b / 1000.0 if b > 100 else b, 2)
    except Exception:
        pass

    _cache[iso] = (now, result)
    return result


def get_today_garmin_stats(force_refresh: bool = False) -> dict[str, Any]:
    """Convenience wrapper for today's Garmin stats (used by app.main and app.mcp.server)."""
    return get_garmin_stats_for_date(date.today(), force_refresh=force_refresh)