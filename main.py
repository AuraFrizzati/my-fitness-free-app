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

from garmin_helper import get_today_garmin_stats
from mcp_server import configure_mcp, router as mcp_router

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
                .gte("date", f"{start_iso}T00:00:00+00:00")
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
        run_km = float(h["running_distance_km"]) if h.get("running_distance_km") is not None else 0.0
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
        "total_run_km": round(sum(d["run_km"] for d in daily_series), 1),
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

    # Pre-compute SVG polyline points for Resting HR (color-blind-safe Paul Tol blue)
    rhr_vals = [(i, d["rhr"]) for i, d in enumerate(daily_series) if d["rhr"] is not None]
    svg_rhr_points = []
    if len(rhr_vals) >= 2:
        min_r = min(v for _, v in rhr_vals) - 1
        max_r = max(v for _, v in rhr_vals) + 1
        span = max(max_r - min_r, 1)
        for i, v in rhr_vals:
            x = round((i / max(window - 1, 1)) * 320, 1)
            y = round(90 - ((v - min_r) / span) * 76, 1)
            svg_rhr_points.append((x, y, daily_series[i]["cycle_phase"], v))

    return templates.TemplateResponse(
        request=request,
        name="trends.html",
        context={
            "window": window,
            "summary": summary,
            "phase_summary": phase_summary,
            "svg_rhr_points": svg_rhr_points,
            "svg_rhr_polyline": " ".join(f"{x},{y}" for x, y, _, _ in svg_rhr_points),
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
