I want to expand my my-fitness-free-app (FastAPI + Supabase + Jinja2 + Tailwind + garminconnect) so it tracks broader health, recovery, and menstrual cycle metrics alongside my nutrition. Please implement the following changes cleanly while keeping the existing PIN-auth flow, / daily logger fast, and color-blind-safe UI consistent:

1. Expand garmin_helper.py
Update get_today_garmin_stats() (keeping the existing 5-minute in-memory cache and /tmp/garmin_tokens token reuse) to also safely fetch and return these fields for a given date:

Recovery: resting_hr (int), sleep_hours (float), sleep_score (int), hrv_status (str), body_battery (int)

Activity: steps (int), running_distance_km (float)

Women's Health: cycle_day (int), cycle_phase (str, e.g., Menstrual / Follicular / Ovulation / Luteal), days_until_period (int)
Wrap each individual Garmin API call in its own try/except so a missing entry (e.g., no sleep score or cycle data for the day) returns None instead of breaking the whole response. Also add a helper to fetch stats for any specified date object (not just today) so both main.py and the backfill script can reuse it.

2. Add a daily_health_metrics table in Supabase
Provide the SQL schema for a new daily_health_metrics table keyed by date (primary key) storing all the Garmin fields above plus total_burned, active_burned, bmr_burned, and updated_at.
Update main.py so whenever today's Garmin stats are fetched (or refreshed via /?refresh_garmin=1), they are upserted into daily_health_metrics—that way we build a real historical dataset without hammering Garmin's API on every page load.

3. Add a one-off backfill_garmin.py script
Create a standalone CLI script backfill_garmin.py that uses the existing .env credentials (GARMIN_EMAIL, GARMIN_PASSWORD, SUPABASE_URL, SUPABASE_KEY) and the reusable date helper from garmin_helper.py to backfill the last 30 days (with an optional --days CLI flag, e.g., --days 60) into daily_health_metrics using upsert on date. Include a short sleep delay (e.g., 1–2 seconds) between dates to avoid rate limits, log progress clearly per date, and skip/continue gracefully if a single day fails.

4. Keep / (templates/index.html) lightweight
Add a compact Health & Cycle pill/row right inside or just below the Daily Summary card showing today's cycle_phase / cycle_day, resting_hr, sleep_hours, and body_battery (gracefully hidden if None). Add a subtle navigation toggle at the top (Today | Trends).

5. Add a new /trends page (templates/trends.html)
Create a mobile-friendly /trends route (PIN-protected like /) that queries the last 30 days (with a toggle for 7d / 30d) from both meals and daily_health_metrics and displays:

Monthly / 30-day Summary Cards: Avg daily intake vs. avg burned (net balance), total running distance (km), avg protein (g), avg sleep (hrs), and avg resting HR.

Cycle Phase Breakdown: A compact comparison showing average resting HR, sleep, calories eaten, and net balance grouped by cycle_phase (Follicular vs. Ovulation vs. Luteal vs. Menstrual).

Daily Trend Chart (clean inline SVG): Plot daily calories / net balance or resting HR across the last 30 days with subtle background bands or colored dots indicating cycle_phase.

6. Update mcp_server.py
Extend the existing nutrition history MCP tool (or add a companion tool) to include daily_health_metrics alongside daily meal totals so I can ask Gemini to analyze correlations between my diet, running distance, sleep, resting HR, and menstrual cycle phase.