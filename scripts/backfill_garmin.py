"""
Backfill historical Garmin health & menstrual cycle metrics into Supabase.

Usage:
    python scripts/backfill_garmin.py --days 365
    python scripts/backfill_garmin.py --days 60 --delay 1.5
"""

import argparse
import os
import sys
import time
from datetime import date, timedelta
from pathlib import Path
from urllib.parse import urlsplit

from dotenv import load_dotenv
from supabase import create_client

# Allow running directly as `python scripts/backfill_garmin.py`
PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app.integrations.garmin import get_garmin_stats_for_date


def _get_supabase():
    url = os.getenv("SUPABASE_URL", "").strip().rstrip("/")
    if url:
        parsed = urlsplit(url)
        if parsed.scheme and parsed.netloc:
            url = f"{parsed.scheme}://{parsed.netloc}"
    key = os.getenv("SUPABASE_KEY", "").strip()
    if not url or not key:
        raise RuntimeError("SUPABASE_URL and SUPABASE_KEY must be set in .env")
    return create_client(url, key)


def main() -> None:
    load_dotenv()

    parser = argparse.ArgumentParser(
        description="Backfill daily Garmin metrics into Supabase daily_health_metrics."
    )
    parser.add_argument(
        "--days",
        type=int,
        default=365,
        help="Number of past days to backfill including today (default: 365)",
    )
    parser.add_argument(
        "--delay",
        type=float,
        default=1.5,
        help="Seconds to wait between Garmin API calls (default: 1.5)",
    )
    args = parser.parse_args()

    supabase = _get_supabase()
    today = date.today()
    success_count = 0
    error_count = 0

    print(f"Starting Garmin backfill for the last {args.days} day(s)...")

    for offset in range(args.days - 1, -1, -1):
        target = today - timedelta(days=offset)
        iso = target.isoformat()
        try:
            payload = get_garmin_stats_for_date(target, force_refresh=True)
            supabase.table("daily_health_metrics").upsert(
                payload, on_conflict="date"
            ).execute()
            success_count += 1
            print(
                f"  [OK] {iso} | kcal={payload['total_burned']} | "
                f"RHR={payload['resting_hr']} | HRV={payload['hrv_score']} | "
                f"VO2={payload['vo2_max']} | FA={payload['fitness_age']} | "
                f"wt={payload['weight_kg']}kg | bmi={payload['bmi']} | "
                f"fat={payload['body_fat_pct']}% | muscle={payload['muscle_mass_kg']}kg | "
                f"bone={payload['bone_mass_kg']}kg | sleep={payload['sleep_hours']}h | "
                f"run={payload['running_distance_km']}km | "
                f"cycle={payload['cycle_phase']} (d{payload['cycle_day']})"
            )
        except Exception as exc:
            error_count += 1
            print(f"  [ERR] {iso} | {exc}")

        if offset > 0:
            time.sleep(args.delay)

    print(f"Done. Upserted: {success_count}, Failed: {error_count}.")


if __name__ == "__main__":
    main()