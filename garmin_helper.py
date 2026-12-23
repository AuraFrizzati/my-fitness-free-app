"""
Optional Garmin Connect helper for reading today's calories burned.

Uses the unofficial `garminconnect` library with an in-memory cache (5 min)
and token storage in /tmp so page loads stay fast and avoid rate limits.
"""

import os
import time
from datetime import date
from typing import Any, Optional

from garminconnect import Garmin

CACHE_TTL_SECONDS = 300  # 5 minutes
TOKEN_DIR = "/tmp/garmin_tokens"

_cache: dict[str, Any] = {
    "date": None,
    "fetched_at": 0.0,
    "data": None,
    "error": None,
}
_client: Optional[Garmin] = None


def is_garmin_configured() -> bool:
    """Return True if GARMIN_EMAIL and GARMIN_PASSWORD are set."""
    email = os.getenv("GARMIN_EMAIL", "").strip()
    password = os.getenv("GARMIN_PASSWORD", "").strip()
    return bool(email and password)


def _get_garmin_client() -> Garmin:
    """Return a logged-in Garmin client, reusing cached tokens when possible."""
    global _client
    if _client is not None:
        return _client

    email = os.getenv("GARMIN_EMAIL", "").strip()
    password = os.getenv("GARMIN_PASSWORD", "").strip()
    os.makedirs(TOKEN_DIR, exist_ok=True)

    client = Garmin(email, password)
    try:
        client.login(tokenstore=TOKEN_DIR)
    except Exception:
        # Fallback to fresh login if cached tokens expired or are missing
        client = Garmin(email, password)
        client.login()
        try:
            client.garth.dump(TOKEN_DIR)
        except Exception:
            pass

    _client = client
    return _client


def get_today_garmin_stats(force_refresh: bool = False) -> dict[str, Any]:
    """
    Fetch today's burned calories from Garmin Connect.

    Returns a dict:
        {
            "configured": bool,
            "total_burned": int | None,
            "active_burned": int | None,
            "bmr_burned": int | None,
            "error": str | None,
        }
    """
    if not is_garmin_configured():
        return {
            "configured": False,
            "total_burned": None,
            "active_burned": None,
            "bmr_burned": None,
            "error": None,
        }

    today_iso = date.today().isoformat()
    now = time.time()

    if (
        not force_refresh
        and _cache["date"] == today_iso
        and (now - _cache["fetched_at"]) < CACHE_TTL_SECONDS
        and (_cache["data"] is not None or _cache["error"] is not None)
    ):
        if _cache["data"] is not None:
            return {"configured": True, **_cache["data"], "error": None}
        return {
            "configured": True,
            "total_burned": None,
            "active_burned": None,
            "bmr_burned": None,
            "error": _cache["error"],
        }

    try:
        client = _get_garmin_client()
        stats = client.get_stats(today_iso) or {}
        data = {
            "total_burned": int(round(stats.get("totalKilocalories") or 0)),
            "active_burned": int(round(stats.get("activeKilocalories") or 0)),
            "bmr_burned": int(round(stats.get("bmrKilocalories") or 0)),
        }
        _cache.update({"date": today_iso, "fetched_at": now, "data": data, "error": None})
        return {"configured": True, **data, "error": None}
    except Exception as exc:
        # Reset client so next attempt can re-authenticate cleanly
        global _client
        _client = None
        err_msg = f"Could not fetch Garmin stats: {exc}"
        _cache.update({"date": today_iso, "fetched_at": now, "data": None, "error": err_msg})
        return {
            "configured": True,
            "total_burned": None,
            "active_burned": None,
            "bmr_burned": None,
            "error": err_msg,
        }
