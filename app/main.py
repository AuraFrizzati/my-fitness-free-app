"""
Simple Calorie & Protein Tracker built with FastAPI and Supabase.

Start locally with:
    uvicorn main:app --reload
"""

import hmac
import os
from datetime import date, timedelta
from typing import Optional
from urllib.parse import urlsplit

from dotenv import load_dotenv
from fastapi import FastAPI, Form, Request
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.middleware.sessions import SessionMiddleware
from supabase import Client, create_client

from app.integrations.garmin import get_today_garmin_stats
from app.mcp.server import configure_mcp, router as mcp_router

# 1. Load environment variables from the .env file (if present)
load_dotenv()

SUPABASE_URL = os.getenv("SUPABASE_URL", "").strip().rstrip("/")
if SUPABASE_URL:
    parsed_url = urlsplit(SUPABASE_URL)
    if parsed_url.scheme and parsed_url.netloc:
        SUPABASE_URL = f"{parsed_url.scheme}://{parsed_url.netloc}"
SUPABASE_KEY = os.getenv("SUPABASE_KEY", "").strip()
APP_PIN = os.getenv("APP_PIN", "1234").strip()
SECRET_KEY = os.getenv("SECRET_KEY", "dev-secret-change-me").strip()

# Read daily calorie target from .env, falling back to 2000 kcal
try:
    DAILY_CALORIE_TARGET = int(os.getenv("DAILY_CALORIE_TARGET", "2000"))
except ValueError:
    DAILY_CALORIE_TARGET = 2000

# 2. Create the FastAPI app and configure SessionMiddleware for PIN login cookies
app = FastAPI(title="Simple Calorie Tracker")
app.add_middleware(SessionMiddleware, secret_key=SECRET_KEY)

# Tell FastAPI where our HTML templates and static PWA files live
templates = Jinja2Templates(directory="templates")
app.mount("/static", StaticFiles(directory="static"), name="static")

ALLOWED_MEAL_TYPES = ("Breakfast", "Lunch", "Dinner", "Snack")


def get_supabase_client() -> Optional[Client]:
    """Create a Supabase client if credentials are configured."""
    if (
        not SUPABASE_URL
        or not SUPABASE_KEY
        or "your-project-id" in SUPABASE_URL
        or "your-supabase" in SUPABASE_KEY
    ):
        return None
    return create_client(SUPABASE_URL, SUPABASE_KEY)


# Register the /mcp endpoint and OAuth 2.0 routes for Gemini Custom Connectors
configure_mcp(
    secret_key=SECRET_KEY,
    app_pin=APP_PIN,
    daily_target=DAILY_CALORIE_TARGET,
    get_supabase_fn=get_supabase_client,
)
app.include_router(mcp_router)


def is_authenticated(request: Request) -> bool:
    """Return True if the user has unlocked the app with the PIN."""
    return bool(request.session.get("authenticated"))


@app.get("/manifest.json")
def manifest():
    """Serve the Web App Manifest so Android/iOS can install the app."""
    return FileResponse("static/manifest.json", media_type="application/manifest+json")


@app.get("/", response_class=HTMLResponse)
def home(request: Request, error: Optional[str] = None, refresh_garmin: int = 0):
    """
    Main page:
    - If not logged in, shows the PIN unlock screen.
    - If logged in, loads today's meals from Supabase and shows totals + add form.
    """
    if not is_authenticated(request):
        return templates.TemplateResponse(
            request=request,
            name="index.html",
            context={
                "authenticated": False,
                "error": error,
            },
        )

    today = date.today()
    today_iso = today.isoformat()
    week_start = today - timedelta(days=6)
    week_start_iso = week_start.isoformat()
    meals = []
    week_meals = []
    db_error = None

    supabase = get_supabase_client()
    if supabase is None:
        db_error = (
            "Supabase is not configured yet. Add SUPABASE_URL and SUPABASE_KEY "
            "to your .env file and restart the server."
        )
    else:
        try:
            response = (
                supabase.table("meals")
                .select("*")
                .gte("date", week_start_iso)
                .lte("date", today_iso)
                .order("id", desc=True)
                .execute()
            )
            week_meals = response.data or []
            meals = [m for m in week_meals if m.get("date") == today_iso]
        except Exception as exc:
            db_error = f"Could not load meals from Supabase: {exc}"

    # Calculate today's totals
    total_calories = sum(int(meal.get("calories") or 0) for meal in meals)
    total_protein = round(sum(float(meal.get("protein") or 0) for meal in meals), 1)
    total_carbs = round(sum(float(meal.get("carbs") or 0) for meal in meals), 1)
    total_fat = round(sum(float(meal.get("fat") or 0) for meal in meals), 1)

    # Macro calorie breakdown (4 kcal/g protein, 4 kcal/g carbs, 9 kcal/g fat)
    protein_kcal = total_protein * 4
    carbs_kcal = total_carbs * 4
    fat_kcal = total_fat * 9
    macro_total_kcal = protein_kcal + carbs_kcal + fat_kcal
    if macro_total_kcal > 0:
        protein_pct = round((protein_kcal / macro_total_kcal) * 100)
        carbs_pct = round((carbs_kcal / macro_total_kcal) * 100)
        fat_pct = max(0, 100 - protein_pct - carbs_pct)
    else:
        protein_pct = carbs_pct = fat_pct = 0

    # SVG doughnut chart segment lengths (circumference = 2 * pi * 40 ≈ 251.33)
    circumference = 251.33
    protein_dash = round(circumference * protein_pct / 100, 2)
    carbs_dash = round(circumference * carbs_pct / 100, 2)
    fat_dash = round(circumference * fat_pct / 100, 2)

    # Progress bar percentage (clamped between 0 and 100 for CSS width)
    if DAILY_CALORIE_TARGET > 0:
        raw_percent = round((total_calories / DAILY_CALORIE_TARGET) * 100)
    else:
        raw_percent = 0
    progress_percent = max(0, min(100, raw_percent))
    remaining_calories = DAILY_CALORIE_TARGET - total_calories

    # Fetch optional Garmin burned calories
    garmin = get_today_garmin_stats(force_refresh=bool(refresh_garmin))
    if supabase and garmin.get("total_burned") is not None:
        try:
            supabase.table("daily_health_metrics").upsert(
                garmin, on_conflict="date"
            ).execute()
        except Exception:
            pass  # Keep / fast even if the table isn't created yet
    garmin_burned = garmin.get("total_burned")
    net_calories = total_calories - garmin_burned if garmin_burned is not None else None
    if garmin_burned and garmin_burned > 0:
        garmin_raw_percent = round((total_calories / garmin_burned) * 100)
    else:
        garmin_raw_percent = 0
    garmin_progress_percent = max(0, min(100, garmin_raw_percent))

    # Fetch 7-day Garmin health metrics (burned calories + weight) from Supabase
    week_health_map: dict[str, dict[str, Any]] = {}
    if supabase:
        try:
            health_res = (
                supabase.table("daily_health_metrics")
                .select("date, total_burned, weight_kg")
                .gte("date", week_start_iso)
                .lte("date", today_iso)
                .execute()
            )
            for row in health_res.data or []:
                week_health_map[str(row.get("date") or "")] = row
        except Exception:
            pass
    # Prefer live Garmin data for today
    if garmin.get("total_burned") is not None or garmin.get("weight_kg") is not None:
        today_h = week_health_map.setdefault(today_iso, {"date": today_iso})
        if garmin.get("total_burned") is not None:
            today_h["total_burned"] = garmin["total_burned"]
        if garmin.get("weight_kg") is not None:
            today_h["weight_kg"] = garmin["weight_kg"]

    # Build 7-day calorie & weight bar chart data (SVG viewBox: 320 x 130 / 120)
    daily_totals_map: dict[str, int] = {}
    for m in week_meals:
        d = str(m.get("date") or "")
        daily_totals_map[d] = daily_totals_map.get(d, 0) + int(m.get("calories") or 0)

    weekly_days = []
    for offset in range(7):
        day_obj = week_start + timedelta(days=offset)
        day_iso = day_obj.isoformat()
        h_row = week_health_map.get(day_iso, {})
        burned_val = int(h_row["total_burned"]) if h_row.get("total_burned") is not None else None
        weight_val = round(float(h_row["weight_kg"]), 1) if h_row.get("weight_kg") is not None else None
        weekly_days.append(
            {
                "label": day_obj.strftime("%a"),
                "calories": daily_totals_map.get(day_iso, 0),
                "burned": burned_val,
                "weight_kg": weight_val,
                "is_today": offset == 6,
            }
        )

    max_chart_cal = max(
        [DAILY_CALORIE_TARGET]
        + [d["calories"] for d in weekly_days]
        + [d["burned"] or 0 for d in weekly_days]
        + [100]
    )
    # Plot area for calorie bars: x from 26 to 290, y from 20 (top) to 104 (bottom)
    x_start, x_end = 26.0, 290.0
    cal_top, cal_bottom = 20.0, 104.0
    cal_span = cal_bottom - cal_top
    chart_points = []
    for idx, d in enumerate(weekly_days):
        x = round(x_start + (idx / 6) * (x_end - x_start), 1)
        eaten_h = round((d["calories"] / max_chart_cal) * cal_span, 1) if d["calories"] > 0 else 0.0
        eaten_y = round(cal_bottom - eaten_h, 1)
        burned_h = round(((d["burned"] or 0) / max_chart_cal) * cal_span, 1) if (d["burned"] or 0) > 0 else 0.0
        burned_y = round(cal_bottom - burned_h, 1)
        chart_points.append(
            {
                **d,
                "x": x,
                "eaten_y": eaten_y,
                "eaten_h": eaten_h,
                "burned_y": burned_y,
                "burned_h": burned_h,
                "top_y": min(eaten_y if eaten_h > 0 else cal_bottom, burned_y if burned_h > 0 else cal_bottom),
            }
        )

    target_y = round(
        cal_bottom - (DAILY_CALORIE_TARGET / max_chart_cal) * cal_span, 1
    )
    logged_days = [d["calories"] for d in weekly_days if d["calories"] > 0]
    weekly_avg_calories = round(sum(logged_days) / len(logged_days)) if logged_days else 0
    burned_days = [d["burned"] for d in weekly_days if d["burned"] is not None and d["burned"] > 0]
    weekly_avg_burned = round(sum(burned_days) / len(burned_days)) if burned_days else None

    # Build 7-day weight bar chart data (SVG viewBox: 320 x 120)
    weight_vals = [d["weight_kg"] for d in weekly_days if d["weight_kg"] is not None]
    latest_weight = weight_vals[-1] if weight_vals else None
    w_top, w_bottom = 22.0, 96.0
    w_span = w_bottom - w_top
    if weight_vals:
        w_min = max(0.0, min(weight_vals) - 2.0)
        w_max = max(weight_vals) + 1.0
        w_range = max(w_max - w_min, 1.0)
    else:
        w_min, w_range = 0.0, 1.0

    weight_bars = []
    for idx, d in enumerate(weekly_days):
        x = round(x_start + (idx / 6) * (x_end - x_start), 1)
        w_val = d["weight_kg"]
        if w_val is not None:
            w_h = max(6.0, round(((w_val - w_min) / w_range) * w_span, 1))
            w_y = round(w_bottom - w_h, 1)
        else:
            w_h, w_y = 0.0, w_bottom
        weight_bars.append({**d, "x": x, "w_y": w_y, "w_h": w_h})

    return templates.TemplateResponse(
        request=request,
        name="index.html",
        context={
            "authenticated": True,
            "today_display": today.strftime("%A, %b %d"),
            "meals": meals,
            "meal_types": ALLOWED_MEAL_TYPES,
            "total_calories": total_calories,
            "total_protein": total_protein,
            "total_carbs": total_carbs,
            "total_fat": total_fat,
            "protein_pct": protein_pct,
            "carbs_pct": carbs_pct,
            "fat_pct": fat_pct,
            "macro_total_kcal": round(macro_total_kcal),
            "circumference": circumference,
            "protein_dash": protein_dash,
            "carbs_dash": carbs_dash,
            "fat_dash": fat_dash,
            "daily_target": DAILY_CALORIE_TARGET,
            "remaining_calories": remaining_calories,
            "progress_percent": progress_percent,
            "raw_percent": raw_percent,
            "garmin": garmin,
            "net_calories": net_calories,
            "garmin_raw_percent": garmin_raw_percent,
            "garmin_progress_percent": garmin_progress_percent,
            "chart_points": chart_points,
            "target_y": target_y,
            "weekly_avg_calories": weekly_avg_calories,
            "weekly_avg_burned": weekly_avg_burned,
            "weight_bars": weight_bars,
            "latest_weight": latest_weight,
            "has_weight_data": bool(weight_vals),
            "db_error": db_error,
            "error": error,
        },
    )

@app.get("/trends", response_class=HTMLResponse)
def trends_page(request: Request, days: int = 30):
    if not request.session.get("authenticated"):
        return RedirectResponse(url="/", status_code=303)

    window = 7 if days == 7 else 30
    today = date.today()
    start_date = today - timedelta(days=window - 1)
    start_iso = start_date.isoformat()

    supabase = get_supabase_client()
    meals_rows = []
    health_rows = []
    db_error = None

    if supabase:
        try:
            meals_res = (
                supabase.table("meals")
                .select("date, calories, protein")
                .gte("date", start_iso)
                .lte("date", today.isoformat())
                .execute()
            )
            meals_rows = meals_res.data or []

            health_res = (
                supabase.table("daily_health_metrics")
                .select("*")
                .gte("date", start_iso)
                .order("date", desc=False)
                .execute()
            )
            health_rows = health_res.data or []
        except Exception as exc:
            db_error = f"Could not load trends: {exc}"

    # Group meal totals by date
    meals_by_day: dict[str, dict[str, float]] = {}
    for row in meals_rows:
        d = str(row.get("date") or "")[:10]  # YYYY-MM-DD
        if not d:
            continue
        entry = meals_by_day.setdefault(d, {"calories": 0.0, "protein": 0.0})
        entry["calories"] += float(row.get("calories") or 0)
        entry["protein"] += float(row.get("protein") or 0)

    health_by_day = {str(r["date"]): r for r in health_rows}

    daily_series = []
    phase_buckets: dict[str, dict[str, list[float]]] = {}

    for offset in range(window):
        d_iso = (start_date + timedelta(days=offset)).isoformat()
        m = meals_by_day.get(d_iso, {"calories": 0.0, "protein": 0.0})
        h = health_by_day.get(d_iso, {})

        eaten = round(m["calories"]) if m["calories"] > 0 else None
        protein = round(m["protein"]) if m["protein"] > 0 else None
        burned = h.get("total_burned")
        net = (eaten - burned) if (eaten is not None and burned is not None) else None
        rhr = h.get("resting_hr")
        sleep = float(h["sleep_hours"]) if h.get("sleep_hours") is not None else None
        run_km = float(h["running_distance_km"]) if h.get("running_distance_km") is not None else None
        body_battery = h.get("body_battery")
        hrv_score = h.get("hrv_score")
        weight_kg = float(h["weight_kg"]) if h.get("weight_kg") is not None else None
        bmi = float(h["bmi"]) if h.get("bmi") is not None else None
        vo2_max = float(h["vo2_max"]) if h.get("vo2_max") is not None else None
        fitness_age = float(h["fitness_age"]) if h.get("fitness_age") is not None else None
        phase = h.get("cycle_phase")

        daily_series.append({
            "date": d_iso,
            "label": d_iso[5:],  # MM-DD
            "eaten": eaten,
            "protein": protein,
            "burned": burned,
            "net": net,
            "rhr": rhr,
            "sleep": sleep,
            "run_km": run_km,
            "body_battery": body_battery,
            "hrv_score": hrv_score,
            "weight_kg": weight_kg,
            "bmi": bmi,
            "vo2_max": vo2_max,
            "fitness_age": fitness_age,
            "cycle_phase": phase,
        })

        if phase:
            b = phase_buckets.setdefault(
                phase, {"rhr": [], "sleep": [], "eaten": [], "net": []}
            )
            if rhr is not None:
                b["rhr"].append(rhr)
            if sleep is not None:
                b["sleep"].append(sleep)
            if eaten is not None:
                b["eaten"].append(eaten)
            if net is not None:
                b["net"].append(net)

    def _avg(vals: list[float]) -> Optional[float]:
        return round(sum(vals) / len(vals), 1) if vals else None

    summary = {
        "avg_eaten": _avg([d["eaten"] for d in daily_series if d["eaten"] is not None]),
        "avg_burned": _avg([d["burned"] for d in daily_series if d["burned"] is not None]),
        "avg_protein": _avg([d["protein"] for d in daily_series if d["protein"] is not None]),
        "avg_sleep": _avg([d["sleep"] for d in daily_series if d["sleep"] is not None]),
        "avg_rhr": _avg([d["rhr"] for d in daily_series if d["rhr"] is not None]),
        "total_run_km": round(sum(d["run_km"] for d in daily_series if d["run_km"] is not None), 1),
        "avg_weight": _avg([d["weight_kg"] for d in daily_series if d["weight_kg"] is not None]),
        "avg_bmi": _avg([d["bmi"] for d in daily_series if d["bmi"] is not None]),
        "avg_vo2_max": _avg([d["vo2_max"] for d in daily_series if d["vo2_max"] is not None]),
        "avg_fitness_age": _avg([d["fitness_age"] for d in daily_series if d["fitness_age"] is not None]),
    }

    phase_order = ["Menstrual", "Follicular", "Ovulation", "Luteal"]
    phase_summary = []
    for p in phase_order:
        if p in phase_buckets:
            b = phase_buckets[p]
            phase_summary.append({
                "phase": p,
                "days": max(len(b["rhr"]), len(b["sleep"]), len(b["eaten"]), 1),
                "avg_rhr": _avg(b["rhr"]),
                "avg_sleep": _avg(b["sleep"]),
                "avg_eaten": _avg(b["eaten"]),
                "avg_net": _avg(b["net"]),
            })

    # Shared SVG geometry (viewBox 340 x 125) for all 4 stacked /trends charts
    x_left, x_right = 30.0, 310.0
    y_top, y_bottom = 14.0, 98.0
    y_span = y_bottom - y_top
    step_w = (x_right - x_left) / max(window, 1)
    bar_w = round(max(3.5, min(24.0, step_w * 0.68)), 1)
    half_bar_w = round(max(2.0, min(11.0, step_w * 0.34)), 1)

    def _day_x(idx: int) -> float:
        return round(x_left + (idx + 0.5) * step_w, 1)

    def _build_segments(points: list[Optional[tuple[float, float]]]) -> tuple[list[str], list[tuple[float, float]]]:
        """Split a series with None gaps into contiguous polyline strings + isolated dots."""
        polylines: list[str] = []
        dots: list[tuple[float, float]] = []
        current: list[tuple[float, float]] = []
        for pt in points:
            if pt is None:
                if len(current) >= 2:
                    polylines.append(" ".join(f"{px},{py}" for px, py in current))
                elif len(current) == 1:
                    dots.append(current[0])
                current = []
            else:
                current.append(pt)
                dots.append(pt)
        if len(current) >= 2:
            polylines.append(" ".join(f"{px},{py}" for px, py in current))
        return polylines, dots

    if window == 7:
        x_ticks = [{"x": _day_x(i), "label": daily_series[i]["label"]} for i in range(window)]
    else:
        tick_indices = [0, 7, 14, 21, window - 1]
        x_ticks = [{"x": _day_x(i), "label": daily_series[i]["label"]} for i in tick_indices]

    # 1) Resting HR & Cycle Phase (bar chart + 7-day rolling avg line + Y-axis)
    rhr_raw = [d["rhr"] for d in daily_series if d["rhr"] is not None]
    rhr_bars = []
    rhr_avg7_pts: list[Optional[tuple[float, float]]] = []
    rhr_y_ticks: list[dict[str, Any]] = []
    if rhr_raw:
        rhr_min = max(30, int(min(rhr_raw)) - 3)
        rhr_max = int(max(rhr_raw)) + 2
        rhr_span = max(rhr_max - rhr_min, 1)
        rhr_mid = round((rhr_min + rhr_max) / 2)
        for val in (rhr_min, rhr_mid, rhr_max):
            ty = round(y_bottom - ((val - rhr_min) / rhr_span) * y_span, 1)
            rhr_y_ticks.append({"y": ty, "label": str(val)})
        for i, d in enumerate(daily_series):
            cx = _day_x(i)
            if d["rhr"] is not None:
                bh = max(3.0, round(((d["rhr"] - rhr_min) / rhr_span) * y_span, 1))
                by = round(y_bottom - bh, 1)
                rhr_bars.append({
                    "x": round(cx - bar_w / 2, 1),
                    "y": by,
                    "w": bar_w,
                    "h": bh,
                    "phase": d["cycle_phase"],
                    "val": d["rhr"],
                    "date": d["label"],
                })
            # 7-day rolling average
            win_vals = [daily_series[j]["rhr"] for j in range(max(0, i - 6), i + 1) if daily_series[j]["rhr"] is not None]
            if d["rhr"] is not None and win_vals:
                avg7 = sum(win_vals) / len(win_vals)
                ay = round(y_bottom - ((avg7 - rhr_min) / rhr_span) * y_span, 1)
                rhr_avg7_pts.append((cx, ay))
            else:
                rhr_avg7_pts.append(None)
    rhr_avg7_lines, _ = _build_segments(rhr_avg7_pts)

    # 2) Calories & Net Balance (eaten + burned bars, net kcal line)
    cal_vals = [d["eaten"] for d in daily_series if d["eaten"] is not None] + [d["burned"] for d in daily_series if d["burned"] is not None]
    net_vals = [d["net"] for d in daily_series if d["net"] is not None]
    cal_bars = []
    net_pts: list[Optional[tuple[float, float]]] = []
    cal_y_ticks: list[dict[str, Any]] = []
    net_zero_y: Optional[float] = None
    if cal_vals or net_vals:
        c_min = min([0] + net_vals)
        c_max = max([DAILY_CALORIE_TARGET] + cal_vals + net_vals + [100])
        c_span = max(c_max - c_min, 1)
        def _cal_y(v: float) -> float:
            return round(y_bottom - ((v - c_min) / c_span) * y_span, 1)
        net_zero_y = _cal_y(0)
        for val in (round(c_min), round((c_min + c_max) / 2), round(c_max)):
            cal_y_ticks.append({"y": _cal_y(val), "label": str(val)})
        for i, d in enumerate(daily_series):
            cx = _day_x(i)
            e_y = e_h = b_y = b_h = None
            if d["burned"] is not None and d["burned"] > 0:
                b_y = _cal_y(d["burned"])
                b_h = max(2.0, round(net_zero_y - b_y, 1))
            if d["eaten"] is not None and d["eaten"] > 0:
                e_y = _cal_y(d["eaten"])
                e_h = max(2.0, round(net_zero_y - e_y, 1))
            cal_bars.append({
                "cx": cx,
                "e_x": round(cx - half_bar_w, 1),
                "b_x": cx,
                "w": half_bar_w,
                "e_y": e_y,
                "e_h": e_h,
                "b_y": b_y,
                "b_h": b_h,
                "eaten": d["eaten"],
                "burned": d["burned"],
                "date": d["label"],
            })
            net_pts.append((cx, _cal_y(d["net"])) if d["net"] is not None else None)
    net_lines, net_dots = _build_segments(net_pts)

    # 3) Protein / Calories & Sleep (bars for protein g OR calories kcal on left axis, line for sleep h on right axis)
    prot_vals = [d["protein"] for d in daily_series if d["protein"] is not None]
    sleep_vals = [d["sleep"] for d in daily_series if d["sleep"] is not None]
    eaten_only_vals = [d["eaten"] for d in daily_series if d["eaten"] is not None]
    prot_bars = []
    eaten_bars_psc = []
    sleep_pts: list[Optional[tuple[float, float]]] = []
    prot_y_ticks: list[dict[str, Any]] = []
    eaten_y_ticks: list[dict[str, Any]] = []
    sleep_y_ticks: list[dict[str, Any]] = []
    if prot_vals or sleep_vals or eaten_only_vals:
        p_max = max(prot_vals + [80])
        s_max = max(sleep_vals + [10.0])
        k_max = max(eaten_only_vals + [DAILY_CALORIE_TARGET])
        for val in (0, round(p_max / 2), round(p_max)):
            py = round(y_bottom - (val / max(p_max, 1)) * y_span, 1)
            prot_y_ticks.append({"y": py, "label": f"{val}g"})
        for val in (0, round(k_max / 2), round(k_max)):
            ky = round(y_bottom - (val / max(k_max, 1)) * y_span, 1)
            eaten_y_ticks.append({"y": ky, "label": f"{val}"})
        for val in (0, round(s_max / 2, 1), round(s_max, 1)):
            sy = round(y_bottom - (val / max(s_max, 0.1)) * y_span, 1)
            sleep_y_ticks.append({"y": sy, "label": f"{val}h"})
        for i, d in enumerate(daily_series):
            cx = _day_x(i)
            if d["protein"] is not None:
                ph = max(2.0, round((d["protein"] / max(p_max, 1)) * y_span, 1))
                prot_bars.append({
                    "x": round(cx - bar_w / 2, 1),
                    "y": round(y_bottom - ph, 1),
                    "w": bar_w,
                    "h": ph,
                    "val": d["protein"],
                    "date": d["label"],
                })
            if d["eaten"] is not None:
                eh = max(2.0, round((d["eaten"] / max(k_max, 1)) * y_span, 1))
                eaten_bars_psc.append({
                    "x": round(cx - bar_w / 2, 1),
                    "y": round(y_bottom - eh, 1),
                    "w": bar_w,
                    "h": eh,
                    "val": d["eaten"],
                    "date": d["label"],
                })
            sleep_pts.append((cx, round(y_bottom - (d["sleep"] / max(s_max, 0.1)) * y_span, 1)) if d["sleep"] is not None else None)
    sleep_lines, sleep_dots = _build_segments(sleep_pts)

    # 4) Running & Recovery (bars for running km, line for Body Battery 0-100 OR HRV ms on right axis)
    run_vals = [d["run_km"] for d in daily_series if d["run_km"] is not None]
    bb_vals = [d["body_battery"] for d in daily_series if d["body_battery"] is not None]
    hrv_vals = [d["hrv_score"] for d in daily_series if d["hrv_score"] is not None]
    run_bars = []
    bb_pts: list[Optional[tuple[float, float]]] = []
    hrv_pts: list[Optional[tuple[float, float]]] = []
    run_y_ticks: list[dict[str, Any]] = []
    bb_y_ticks: list[dict[str, Any]] = []
    hrv_y_ticks: list[dict[str, Any]] = []
    if run_vals or bb_vals or hrv_vals:
        r_max = max(run_vals + [5.0])
        for val in (0, round(r_max / 2, 1), round(r_max, 1)):
            ry = round(y_bottom - (val / max(r_max, 0.1)) * y_span, 1)
            run_y_ticks.append({"y": ry, "label": f"{val}"})
        for val in (0, 50, 100):
            by = round(y_bottom - (val / 100.0) * y_span, 1)
            bb_y_ticks.append({"y": by, "label": str(val)})
        if hrv_vals:
            h_min = max(0, int(min(hrv_vals)) - 5)
            h_max = int(max(hrv_vals)) + 5
            h_span = max(h_max - h_min, 1)
            for val in (h_min, round((h_min + h_max) / 2), h_max):
                hy = round(y_bottom - ((val - h_min) / h_span) * y_span, 1)
                hrv_y_ticks.append({"y": hy, "label": f"{val}"})
        else:
            h_min, h_span = 0, 1
        for i, d in enumerate(daily_series):
            cx = _day_x(i)
            if d["run_km"] is not None and d["run_km"] > 0:
                rh = max(2.0, round((d["run_km"] / max(r_max, 0.1)) * y_span, 1))
                run_bars.append({
                    "x": round(cx - bar_w / 2, 1),
                    "y": round(y_bottom - rh, 1),
                    "w": bar_w,
                    "h": rh,
                    "val": d["run_km"],
                    "date": d["label"],
                })
            bb_pts.append((cx, round(y_bottom - (d["body_battery"] / 100.0) * y_span, 1)) if d["body_battery"] is not None else None)
            hrv_pts.append((cx, round(y_bottom - ((d["hrv_score"] - h_min) / h_span) * y_span, 1)) if d["hrv_score"] is not None else None)
    bb_lines, bb_dots = _build_segments(bb_pts)
    hrv_lines, hrv_dots = _build_segments(hrv_pts)

    return templates.TemplateResponse(
        request=request,
        name="trends.html",
        context={
            "window": window,
            "summary": summary,
            "phase_summary": phase_summary,
            "x_ticks": x_ticks,
            "rhr_bars": rhr_bars,
            "rhr_avg7_lines": rhr_avg7_lines,
            "rhr_y_ticks": rhr_y_ticks,
            "cal_bars": cal_bars,
            "net_lines": net_lines,
            "net_dots": net_dots,
            "cal_y_ticks": cal_y_ticks,
            "net_zero_y": net_zero_y,
            "prot_bars": prot_bars,
            "eaten_bars_psc": eaten_bars_psc,
            "sleep_lines": sleep_lines,
            "sleep_dots": sleep_dots,
            "prot_y_ticks": prot_y_ticks,
            "eaten_y_ticks": eaten_y_ticks,
            "sleep_y_ticks": sleep_y_ticks,
            "run_bars": run_bars,
            "bb_lines": bb_lines,
            "bb_dots": bb_dots,
            "hrv_lines": hrv_lines,
            "hrv_dots": hrv_dots,
            "run_y_ticks": run_y_ticks,
            "bb_y_ticks": bb_y_ticks,
            "hrv_y_ticks": hrv_y_ticks,
            "db_error": db_error,
        },
    )

@app.post("/login")
def login(request: Request, pin: str = Form(...)):
    """Check the submitted PIN against APP_PIN and save login state in session."""
    if hmac.compare_digest(pin.strip(), APP_PIN):
        request.session["authenticated"] = True
        return RedirectResponse(url="/", status_code=303)

    return RedirectResponse(url="/?error=Incorrect+PIN.+Please+try+again.", status_code=303)


@app.post("/logout")
def logout(request: Request):
    """Clear the session cookie and return to the PIN screen."""
    request.session.clear()
    return RedirectResponse(url="/", status_code=303)


@app.post("/add")
def add_meal(
    request: Request,
    meal_type: str = Form(...),
    food_name: str = Form(...),
    calories: int = Form(...),
    protein: float = Form(0),
    carbs: float = Form(0),
    fat: float = Form(0),
):
    """Insert a new meal for today into Supabase."""
    if not is_authenticated(request):
        return RedirectResponse(url="/", status_code=303)

    clean_name = food_name.strip()
    if (
        meal_type not in ALLOWED_MEAL_TYPES
        or not clean_name
        or calories < 0
        or protein < 0
        or carbs < 0
        or fat < 0
    ):
        return RedirectResponse(
            url="/?error=Please+enter+a+valid+food+name,+calories,+and+macros.",
            status_code=303,
        )

    supabase = get_supabase_client()
    if supabase is None:
        return RedirectResponse(url="/", status_code=303)

    try:
        supabase.table("meals").insert(
            {
                "date": date.today().isoformat(),
                "meal_type": meal_type,
                "food_name": clean_name,
                "calories": calories,
                "protein": round(protein, 1),
                "carbs": round(carbs, 1),
                "fat": round(fat, 1),
            }
        ).execute()
    except Exception as exc:
        return RedirectResponse(
            url=f"/?error=Failed+to+save+meal:+{exc}",
            status_code=303,
        )

    return RedirectResponse(url="/", status_code=303)


@app.post("/delete/{meal_id}")
def delete_meal(request: Request, meal_id: int):
    """Delete a meal by its ID from Supabase."""
    if not is_authenticated(request):
        return RedirectResponse(url="/", status_code=303)

    supabase = get_supabase_client()
    if supabase is not None:
        try:
            supabase.table("meals").delete().eq("id", meal_id).execute()
        except Exception as exc:
            return RedirectResponse(
                url=f"/?error=Failed+to+delete+meal:+{exc}",
                status_code=303,
            )

    return RedirectResponse(url="/", status_code=303)


@app.get("/labs", response_class=HTMLResponse)
def labs_page(
    request: Request,
    sample_type: str = "",
    flagged: int = 0,
    q: str = "",
    error: Optional[str] = None,
):
    """Read-only view of blood and urine lab test results pivoted by marker across dates."""
    if not is_authenticated(request):
        return RedirectResponse(url="/", status_code=303)

    sample_filter = sample_type.strip()
    if sample_filter not in ("Blood", "Urine", "Other"):
        sample_filter = ""
    search_q = q.strip()
    flagged_only = bool(flagged)

    db_error = None
    rows = []
    supabase = get_supabase_client()
    if supabase is None:
        db_error = (
            "Supabase is not configured yet. Add SUPABASE_URL and SUPABASE_KEY "
            "to your .env file and restart the server."
        )
    else:
        try:
            query = supabase.table("lab_results").select("*")
            if sample_filter:
                query = query.eq("sample_type", sample_filter)
            if search_q:
                query = query.ilike("marker_name", f"%{search_q}%")
            res = (
                query.order("test_date", desc=True)
                .order("sample_type", desc=False)
                .order("panel", desc=False)
                .order("marker_name", desc=False)
                .limit(1000)
                .execute()
            )
            rows = res.data or []
        except Exception as exc:
            db_error = f"Could not load lab results: {exc}"

    # Group by sample_type, then pivot each marker across test_date columns (latest -> earliest).
    sample_order = ["Blood", "Urine", "Other"]
    by_sample: dict[str, dict[str, dict]] = {}
    all_dates: set[str] = set()
    flagged_total = 0

    for r in rows:
        s_type = str(r.get("sample_type") or "Other")
        t_date = str(r.get("test_date") or "")
        m_name = str(r.get("marker_name") or "").strip()
        if not m_name:
            continue
        m_key = m_name.lower()
        if t_date:
            all_dates.add(t_date)

        markers = by_sample.setdefault(s_type, {})
        # Rows arrive ordered by test_date DESC, so the first time we see a marker is its latest result.
        marker_entry = markers.get(m_key)
        if marker_entry is None:
            marker_entry = {
                "marker_name": m_name,
                "original_name": r.get("original_name"),
                "panel": r.get("panel") or "",
                "unit": r.get("unit") or "",
                "ref_text": r.get("ref_text"),
                "ref_low": r.get("ref_low"),
                "ref_high": r.get("ref_high"),
                "latest_flag": r.get("flag"),
                "latest_date": t_date,
                "by_date": {},
            }
            markers[m_key] = marker_entry

        # Keep the first (most recent) entry if a marker appears twice on the same date.
        if t_date and t_date not in marker_entry["by_date"]:
            marker_entry["by_date"][t_date] = r

    groups = []
    total_markers = 0
    ordered_samples = [s for s in sample_order if s in by_sample] + [
        s for s in sorted(by_sample.keys()) if s not in sample_order
    ]

    for s_type in ordered_samples:
        markers_dict = by_sample[s_type]
        kept_markers = []
        for entry in markers_dict.values():
            is_latest_flagged = entry["latest_flag"] in ("low", "high", "abnormal")
            if is_latest_flagged:
                flagged_total += 1
            if flagged_only and not is_latest_flagged:
                continue
            kept_markers.append(entry)

        if not kept_markers:
            continue

        # Collect distinct dates for this sample type, sorted latest -> earliest.
        dates = sorted(
            {d for m in kept_markers for d in m["by_date"].keys()},
            reverse=True,
        )
        kept_markers.sort(key=lambda m: (m["panel"].lower(), m["marker_name"].lower()))
        total_markers += len(kept_markers)

        groups.append(
            {
                "sample_type": s_type,
                "dates": dates,
                "markers": kept_markers,
            }
        )

    return templates.TemplateResponse(
        request=request,
        name="labs.html",
        context={
            "groups": groups,
            "total_markers": total_markers,
            "total_dates": len(all_dates),
            "flagged_total": flagged_total,
            "sample_filter": sample_filter,
            "flagged_only": flagged_only,
            "search_q": search_q,
            "db_error": db_error,
            "error": error,
        },
    )


@app.post("/labs/delete/{result_id}")
def delete_lab_result_route(request: Request, result_id: int):
    """Delete a single lab result row by ID."""
    if not is_authenticated(request):
        return RedirectResponse(url="/", status_code=303)

    supabase = get_supabase_client()
    if supabase is not None:
        try:
            supabase.table("lab_results").delete().eq("id", result_id).execute()
        except Exception as exc:
            return RedirectResponse(
                url=f"/labs?error=Failed+to+delete+result:+{exc}",
                status_code=303,
            )

    return RedirectResponse(url="/labs", status_code=303)
