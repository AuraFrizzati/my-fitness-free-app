"""
MCP (Model Context Protocol) server + lightweight OAuth 2.0 (PKCE) for Gemini.

Allows Gemini (web & mobile) to connect via Connectors -> + Custom
using https://<your-app>.onrender.com/mcp and log/read/delete meals
protected by your APP_PIN.
"""

import base64
import hashlib
import hmac
import html
import json
import os
import secrets
from datetime import date, timedelta
from typing import Any, Callable, Optional

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer
from supabase import Client

from garmin_helper import get_today_garmin_stats

router = APIRouter()

ALLOWED_MEAL_TYPES = ("Breakfast", "Lunch", "Dinner", "Snack")
ACCESS_TOKEN_MAX_AGE = 60 * 60 * 24 * 30  # 30 days
REFRESH_TOKEN_MAX_AGE = 60 * 60 * 24 * 90  # 90 days
AUTH_CODE_MAX_AGE = 60 * 10  # 10 minutes

# These are configured when register_mcp() is called from main.py
_secret_key = "dev-secret-change-me"
_app_pin = "1234"
_daily_target = 2000
_get_supabase: Callable[[], Optional[Client]] = lambda: None


def configure_mcp(
    secret_key: str,
    app_pin: str,
    daily_target: int,
    get_supabase_fn: Callable[[], Optional[Client]],
) -> None:
    """Bind app configuration and Supabase factory from main.py."""
    global _secret_key, _app_pin, _daily_target, _get_supabase
    _secret_key = secret_key
    _app_pin = app_pin
    _daily_target = daily_target
    _get_supabase = get_supabase_fn


def _serializer(salt: str) -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(_secret_key, salt=salt)


def _get_base_url(request: Request) -> str:
    """Return the external base URL (respecting Render's X-Forwarded-Proto)."""
    proto = request.headers.get("x-forwarded-proto", request.url.scheme).split(",")[0].strip()
    host = request.headers.get("x-forwarded-host") or request.headers.get("host") or request.url.netloc
    return f"{proto}://{host}".rstrip("/")


def _verify_pkce_s256(code_verifier: str, code_challenge: str) -> bool:
    """Verify PKCE S256 challenge."""
    digest = hashlib.sha256(code_verifier.encode("ascii")).digest()
    computed = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return hmac.compare_digest(computed, code_challenge)


def _verify_bearer_token(request: Request) -> bool:
    """Return True if Authorization: Bearer <token> is valid."""
    auth_header = request.headers.get("authorization", "")
    if not auth_header.lower().startswith("bearer "):
        return False
    token = auth_header[7:].strip()
    if not token:
        return False
    try:
        data = _serializer("mcp-access-token").loads(token, max_age=ACCESS_TOKEN_MAX_AGE)
        return data.get("scope") == "meals"
    except (BadSignature, SignatureExpired):
        return False


# ---------------------------------------------------------------------------
# OAuth 2.0 Discovery & Dynamic Client Registration (MCP Auth Spec)
# ---------------------------------------------------------------------------

@router.get("/.well-known/oauth-protected-resource")
@router.get("/.well-known/oauth-protected-resource/mcp")
def oauth_protected_resource(request: Request):
    base = _get_base_url(request)
    return {
        "resource": f"{base}/mcp",
        "authorization_servers": [base],
        "scopes_supported": ["meals"],
        "bearer_methods_supported": ["header"],
    }


@router.get("/.well-known/oauth-authorization-server")
def oauth_authorization_server(request: Request):
    base = _get_base_url(request)
    return {
        "issuer": base,
        "authorization_endpoint": f"{base}/oauth/authorize",
        "token_endpoint": f"{base}/oauth/token",
        "registration_endpoint": f"{base}/oauth/register",
        "scopes_supported": ["meals"],
        "response_types_supported": ["code"],
        "grant_types_supported": ["authorization_code", "refresh_token"],
        "code_challenge_methods_supported": ["S256"],
        "token_endpoint_auth_methods_supported": [
            "none",
            "client_secret_post",
            "client_secret_basic",
        ],
    }


@router.post("/oauth/register")
async def oauth_register(request: Request):
    """Dynamic Client Registration (RFC 7591) for clients like Gemini."""
    try:
        body = await request.json()
    except Exception:
        body = {}
    client_id = f"mcp-{secrets.token_hex(8)}"
    return JSONResponse(
        status_code=201,
        content={
            "client_id": client_id,
            "client_name": body.get("client_name", "Gemini Custom Connector"),
            "redirect_uris": body.get("redirect_uris", []),
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "token_endpoint_auth_method": "none",
        },
    )


# ---------------------------------------------------------------------------
# OAuth 2.0 Authorization & Token Endpoints (Gated by APP_PIN)
# ---------------------------------------------------------------------------

def _render_authorize_page(
    client_id: str,
    redirect_uri: str,
    state: str,
    code_challenge: str,
    code_challenge_method: str,
    error: str = "",
) -> HTMLResponse:
    err_html = (
        f'<div class="mb-4 rounded-xl bg-rose-50 px-3.5 py-2.5 text-sm text-rose-700 ring-1 ring-rose-200">{html.escape(error)}</div>'
        if error
        else ""
    )
    page = f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>Authorize Calorie Tracker</title>
  <script src="https://cdn.tailwindcss.com"></script>
</head>
<body class="min-h-screen bg-slate-50 text-slate-900 antialiased">
  <div class="mx-auto max-w-md px-4 pt-12">
    <div class="rounded-3xl bg-white p-6 shadow-sm ring-1 ring-slate-200/80">
      <div class="mb-5 text-center">
        <div class="mx-auto mb-3 flex h-12 w-12 items-center justify-center rounded-2xl bg-emerald-100 text-2xl">🥗</div>
        <h1 class="text-xl font-bold text-slate-900">Connect Gemini</h1>
        <p class="mt-1 text-sm text-slate-500">Enter your PIN to allow Gemini to view and log your meals.</p>
      </div>
      {err_html}
      <form action="/oauth/authorize" method="post" class="space-y-4">
        <input type="hidden" name="client_id" value="{html.escape(client_id)}" />
        <input type="hidden" name="redirect_uri" value="{html.escape(redirect_uri)}" />
        <input type="hidden" name="state" value="{html.escape(state)}" />
        <input type="hidden" name="code_challenge" value="{html.escape(code_challenge)}" />
        <input type="hidden" name="code_challenge_method" value="{html.escape(code_challenge_method)}" />
        <input
          name="pin"
          type="password"
          inputmode="numeric"
          required
          autofocus
          placeholder="••••"
          class="w-full rounded-2xl border border-slate-200 bg-slate-50 px-4 py-3.5 text-center text-2xl tracking-[0.4em] outline-none focus:border-emerald-500 focus:bg-white focus:ring-2 focus:ring-emerald-500/20"
        />
        <button
          type="submit"
          class="w-full rounded-2xl bg-emerald-600 px-4 py-3.5 text-base font-semibold text-white shadow-sm hover:bg-emerald-700"
        >
          Authorize Access
        </button>
      </form>
    </div>
  </div>
</body>
</html>"""
    return HTMLResponse(page)


@router.get("/oauth/authorize")
def oauth_authorize_get(
    client_id: str = "",
    redirect_uri: str = "",
    state: str = "",
    code_challenge: str = "",
    code_challenge_method: str = "S256",
):
    if not redirect_uri:
        return JSONResponse({"error": "invalid_request", "error_description": "Missing redirect_uri"}, status_code=400)
    return _render_authorize_page(client_id, redirect_uri, state, code_challenge, code_challenge_method)


@router.post("/oauth/authorize")
def oauth_authorize_post(
    pin: str = Form(...),
    client_id: str = Form(""),
    redirect_uri: str = Form(...),
    state: str = Form(""),
    code_challenge: str = Form(""),
    code_challenge_method: str = Form("S256"),
):
    if not hmac.compare_digest(pin.strip(), _app_pin):
        return _render_authorize_page(
            client_id, redirect_uri, state, code_challenge, code_challenge_method,
            error="Incorrect PIN. Please try again.",
        )

    code = _serializer("mcp-auth-code").dumps(
        {
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "code_challenge": code_challenge,
            "code_challenge_method": code_challenge_method,
        }
    )
    sep = "&" if "?" in redirect_uri else "?"
    target = f"{redirect_uri}{sep}code={code}"
    if state:
        target += f"&state={state}"
    return RedirectResponse(url=target, status_code=303)


@router.post("/oauth/token")
async def oauth_token(request: Request):
    form = await request.form()
    grant_type = str(form.get("grant_type", ""))

    if grant_type == "authorization_code":
        code = str(form.get("code", ""))
        redirect_uri = str(form.get("redirect_uri", ""))
        code_verifier = str(form.get("code_verifier", ""))

        try:
            payload = _serializer("mcp-auth-code").loads(code, max_age=AUTH_CODE_MAX_AGE)
        except (BadSignature, SignatureExpired):
            return JSONResponse({"error": "invalid_grant", "error_description": "Invalid or expired code"}, status_code=400)

        if payload.get("redirect_uri") and redirect_uri and payload["redirect_uri"] != redirect_uri:
            return JSONResponse({"error": "invalid_grant", "error_description": "redirect_uri mismatch"}, status_code=400)

        challenge = payload.get("code_challenge", "")
        if challenge:
            if not code_verifier or not _verify_pkce_s256(code_verifier, challenge):
                return JSONResponse({"error": "invalid_grant", "error_description": "PKCE verification failed"}, status_code=400)

    elif grant_type == "refresh_token":
        refresh_token = str(form.get("refresh_token", ""))
        try:
            payload = _serializer("mcp-refresh-token").loads(refresh_token, max_age=REFRESH_TOKEN_MAX_AGE)
            if payload.get("scope") != "meals":
                raise BadSignature("bad scope")
        except (BadSignature, SignatureExpired):
            return JSONResponse({"error": "invalid_grant", "error_description": "Invalid refresh token"}, status_code=400)
    else:
        return JSONResponse({"error": "unsupported_grant_type"}, status_code=400)

    access_token = _serializer("mcp-access-token").dumps({"scope": "meals"})
    new_refresh_token = _serializer("mcp-refresh-token").dumps({"scope": "meals"})
    return {
        "access_token": access_token,
        "token_type": "Bearer",
        "expires_in": ACCESS_TOKEN_MAX_AGE,
        "refresh_token": new_refresh_token,
        "scope": "meals",
    }


# ---------------------------------------------------------------------------
# MCP Streamable HTTP Endpoint (/mcp)
# ---------------------------------------------------------------------------

MCP_TOOLS = [
    {
        "name": "log_meal",
        "description": "Log a meal for today into the Calorie Tracker.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "meal_type": {
                    "type": "string",
                    "enum": list(ALLOWED_MEAL_TYPES),
                    "description": "Meal category: Breakfast, Lunch, Dinner, or Snack.",
                },
                "food_name": {
                    "type": "string",
                    "description": "Short description of the food or meal.",
                },
                "calories": {
                    "type": "integer",
                    "minimum": 0,
                    "description": "Total calories (kcal) as an integer.",
                },
                "protein": {
                    "type": "number",
                    "minimum": 0,
                    "default": 0,
                    "description": "Protein in grams (defaults to 0).",
                },
                "carbs": {
                    "type": "number",
                    "minimum": 0,
                    "default": 0,
                    "description": "Carbohydrates in grams (defaults to 0).",
                },
                "fat": {
                    "type": "number",
                    "minimum": 0,
                    "default": 0,
                    "description": "Fat in grams (defaults to 0).",
                },
            },
            "required": ["meal_type", "food_name", "calories"],
        },
    },
    {
        "name": "get_today_meals",
        "description": "Get today's logged meals, total calories, total protein, and remaining calorie target.",
        "inputSchema": {
            "type": "object",
            "properties": {},
        },
    },
    {
        "name": "get_nutrition_history",
        "description": (
            "Get daily calorie and macronutrient totals over a past date range "
            "(up to 90 days) to analyze diet and health patterns."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "days": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 90,
                    "default": 7,
                    "description": "Number of days to look back including today (default 7, max 90).",
                },
                "include_meals": {
                    "type": "boolean",
                    "default": False,
                    "description": "If true, also list individual meals for each day.",
                },
            },
        },
    },
    {
        "name": "delete_meal",
        "description": "Delete a logged meal by its numeric ID.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "meal_id": {
                    "type": "integer",
                    "description": "The ID of the meal to delete (from get_today_meals).",
                },
            },
            "required": ["meal_id"],
        },
    },
    {
    "name": "get_health_and_nutrition_history",
    "description": (
        "Return daily nutrition totals alongside Garmin recovery, activity, "
        "and menstrual cycle metrics for the last N days (default: 14, max: 90). "
        "Use this to analyze patterns between calorie intake, macros, running "
        "distance, sleep, resting heart rate, HRV, body battery, and cycle phase."
    ),
    "inputSchema": {
        "type": "object",
        "properties": {
            "days": {
                "type": "integer",
                "description": "Number of past days to retrieve (1-90, default 14).",
                "minimum": 1,
                "maximum": 90,
                "default": 14,
            }
        },
        "additionalProperties": False,
    },
    },
]


def _run_mcp_tool(name: str, args: dict[str, Any]) -> tuple[str, bool]:
    """Execute an MCP tool and return (text_output, is_error)."""
    supabase = _get_supabase()
    if supabase is None:
        return "Supabase is not configured on the server.", True

    today_iso = date.today().isoformat()

    if name == "log_meal":
        meal_type = str(args.get("meal_type", "")).strip()
        food_name = str(args.get("food_name", "")).strip()
        try:
            calories = int(args.get("calories", -1))
            protein = round(float(args.get("protein", 0) or 0), 1)
            carbs = round(float(args.get("carbs", 0) or 0), 1)
            fat = round(float(args.get("fat", 0) or 0), 1)
        except (TypeError, ValueError):
            return "Invalid calories or macro number.", True

        if (
            meal_type not in ALLOWED_MEAL_TYPES
            or not food_name
            or calories < 0
            or protein < 0
            or carbs < 0
            or fat < 0
        ):
            return (
                f"Invalid arguments. meal_type must be one of {ALLOWED_MEAL_TYPES}, "
                "food_name non-empty, calories and macros >= 0.",
                True,
            )

        res = supabase.table("meals").insert(
            {
                "date": today_iso,
                "meal_type": meal_type,
                "food_name": food_name,
                "calories": calories,
                "protein": protein,
                "carbs": carbs,
                "fat": fat,
            }
        ).execute()
        row = (res.data or [{}])[0]
        return (
            f"Logged {meal_type}: {food_name} "
            f"({calories} kcal, {protein}g P, {carbs}g C, {fat}g F) [id={row.get('id')}].",
            False,
        )

    if name == "get_today_meals":
        res = (
            supabase.table("meals")
            .select("*")
            .eq("date", today_iso)
            .order("id", desc=True)
            .execute()
        )
        meals = res.data or []
        total_cal = sum(int(m.get("calories") or 0) for m in meals)
        total_prot = round(sum(float(m.get("protein") or 0) for m in meals), 1)
        total_carbs = round(sum(float(m.get("carbs") or 0) for m in meals), 1)
        total_fat = round(sum(float(m.get("fat") or 0) for m in meals), 1)
        remaining = _daily_target - total_cal

        lines = [
            f"Date: {today_iso}",
            f"Total calories eaten: {total_cal} / {_daily_target} kcal ({remaining} kcal remaining)",
            f"Total macros: {total_prot} g protein, {total_carbs} g carbs, {total_fat} g fat",
        ]
        garmin = get_today_garmin_stats()
        if garmin.get("total_burned") is not None:
            net_cal = total_cal - garmin["total_burned"]
            lines.append(
                f"Garmin burned: {garmin['total_burned']} kcal "
                f"(active: {garmin['active_burned']} kcal, resting: {garmin['bmr_burned']} kcal)"
            )
            lines.append(f"Net calories (eaten - burned): {net_cal:+d} kcal")

        lines.append(f"Meals ({len(meals)}):")
        for m in meals:
            lines.append(
                f"- [id={m.get('id')}] {m.get('meal_type')}: {m.get('food_name')} — "
                f"{m.get('calories')} kcal, {m.get('protein') or 0}g P, "
                f"{m.get('carbs') or 0}g C, {m.get('fat') or 0}g F"
            )
        return "\n".join(lines), False

    if name == "get_nutrition_history":
        try:
            days = int(args.get("days", 7) or 7)
        except (TypeError, ValueError):
            return "Invalid days parameter.", True
        days = max(1, min(90, days))
        include_meals = bool(args.get("include_meals", False))

        end_date = date.today()
        start_date = end_date - timedelta(days=days - 1)
        res = (
            supabase.table("meals")
            .select("*")
            .gte("date", start_date.isoformat())
            .lte("date", end_date.isoformat())
            .order("date", desc=True)
            .order("id", desc=True)
            .execute()
        )
        rows = res.data or []

        by_day: dict[str, list[dict[str, Any]]] = {}
        for r in rows:
            d = str(r.get("date") or "")
            by_day.setdefault(d, []).append(r)

        day_summaries = []
        for offset in range(days):
            d_iso = (end_date - timedelta(days=offset)).isoformat()
            day_rows = by_day.get(d_iso, [])
            if not day_rows:
                continue
            cal = sum(int(m.get("calories") or 0) for m in day_rows)
            prot = round(sum(float(m.get("protein") or 0) for m in day_rows), 1)
            carbs = round(sum(float(m.get("carbs") or 0) for m in day_rows), 1)
            fat = round(sum(float(m.get("fat") or 0) for m in day_rows), 1)
            day_summaries.append((d_iso, cal, prot, carbs, fat, day_rows))

        logged_count = len(day_summaries)
        if logged_count == 0:
            return f"No meals logged between {start_date.isoformat()} and {end_date.isoformat()}.", False

        avg_cal = round(sum(d[1] for d in day_summaries) / logged_count)
        avg_prot = round(sum(d[2] for d in day_summaries) / logged_count, 1)
        avg_carbs = round(sum(d[3] for d in day_summaries) / logged_count, 1)
        avg_fat = round(sum(d[4] for d in day_summaries) / logged_count, 1)

        lines = [
            f"Nutrition history ({start_date.isoformat()} to {end_date.isoformat()}, {logged_count}/{days} days logged):",
            f"Daily target: {_daily_target} kcal",
            f"Daily averages (on logged days): {avg_cal} kcal, {avg_prot}g protein, {avg_carbs}g carbs, {avg_fat}g fat",
            "Daily breakdown:",
        ]
        for d_iso, cal, prot, carbs, fat, day_rows in day_summaries:
            lines.append(
                f"- {d_iso}: {cal} kcal | {prot}g P, {carbs}g C, {fat}g F ({len(day_rows)} meals)"
            )
            if include_meals:
                for m in day_rows:
                    lines.append(
                        f"    • {m.get('meal_type')}: {m.get('food_name')} "
                        f"({m.get('calories')} kcal, {m.get('protein') or 0}g P, "
                        f"{m.get('carbs') or 0}g C, {m.get('fat') or 0}g F)"
                    )
        return "\n".join(lines), False

    if name == "delete_meal":
        try:
            meal_id = int(args.get("meal_id"))
        except (TypeError, ValueError):
            return "Invalid meal_id.", True
        supabase.table("meals").delete().eq("id", meal_id).execute()
        return f"Deleted meal id={meal_id}.", False

    if name == "get_health_and_nutrition_history":
        try:
            days = int(args.get("days", 14) or 14)
        except (TypeError, ValueError):
            return "Invalid days parameter.", True
        result = get_health_and_nutrition_history(days=days)
        if "error" in result:
            return str(result["error"]), True
        return json.dumps(result, indent=2), False

    return f"Unknown tool: {name}", True


@router.get("/mcp")
def mcp_get():
    return Response(status_code=405)


@router.post("/mcp")
async def mcp_post(request: Request):
    if not _verify_bearer_token(request):
        base = _get_base_url(request)
        return JSONResponse(
            status_code=401,
            content={"error": "unauthorized"},
            headers={
                "WWW-Authenticate": f'Bearer resource_metadata="{base}/.well-known/oauth-protected-resource"'
            },
        )

    try:
        payload = await request.json()
    except Exception:
        return JSONResponse(
            status_code=400,
            content={"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}},
        )

    req_id = payload.get("id")
    method = payload.get("method", "")
    params = payload.get("params") or {}

    # Notifications have no id
    if req_id is None:
        return Response(status_code=202)

    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": params.get("protocolVersion", "2025-03-26"),
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "calorie-tracker-mcp", "version": "1.0.0"},
            },
        }

    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}

    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": MCP_TOOLS}}

    if method == "tools/call":
        tool_name = str(params.get("name", ""))
        tool_args = params.get("arguments") or {}
        try:
            text_out, is_error = _run_mcp_tool(tool_name, tool_args)
        except Exception as exc:
            text_out, is_error = f"Tool error: {exc}", True
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "content": [{"type": "text", "text": text_out}],
                "isError": is_error,
            },
        }

    return JSONResponse(
        status_code=200,
        content={
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32601, "message": f"Method not found: {method}"},
        },
    )


def get_health_and_nutrition_history(days: int = 14) -> dict[str, Any]:
    """
    Return daily nutrition totals alongside Garmin recovery, activity,
    and menstrual cycle metrics for the last `days` days (default: 14, max: 90).

    Use this to analyze patterns between calorie intake, macros, running
    distance, sleep, resting heart rate, HRV, body battery, and cycle phase.
    """
    window = max(1, min(int(days), 90))
    today = date.today()
    start_date = today - timedelta(days=window - 1)
    start_iso = start_date.isoformat()

    supabase = _get_supabase()
    if not supabase:
        return {"error": "Supabase client is not configured."}

    try:
        meals_res = (
            supabase.table("meals")
            .select("date, calories, protein, carbs, fat")
            .gte("date", start_iso)
            .execute()
        )
        meals_rows = meals_res.data or []
    except Exception as exc:
        return {"error": f"Failed to fetch meals: {exc}"}

    try:
        health_res = (
            supabase.table("daily_health_metrics")
            .select(
                "date, total_burned, active_burned, bmr_burned, "
                "resting_hr, sleep_hours, sleep_score, hrv_status, hrv_score, "
                "body_battery, steps, running_distance_km, "
                "cycle_day, cycle_phase, days_until_period, "
                "vo2_max, fitness_age, weight_kg, bmi, body_fat_pct, "
                "muscle_mass_kg, bone_mass_kg"
            )
            .gte("date", start_iso)
            .order("date", desc=False)
            .execute()
        )
        health_rows = health_res.data or []
    except Exception as exc:
        # Gracefully fall back to meals only if the table isn't populated yet
        health_rows = []

    # Aggregate meals by date
    meals_by_day: dict[str, dict[str, float]] = {}
    for row in meals_rows:
        d = str(row.get("date"))
        bucket = meals_by_day.setdefault(
            d,
            {"calories": 0.0, "protein_g": 0.0, "carbs_g": 0.0, "fat_g": 0.0},
        )
        bucket["calories"] += float(row.get("calories") or 0)
        bucket["protein_g"] += float(row.get("protein") or 0)
        bucket["carbs_g"] += float(row.get("carbs") or 0)
        bucket["fat_g"] += float(row.get("fat") or 0)

    health_by_day = {str(r["date"]): r for r in health_rows}

    daily_records: list[dict[str, Any]] = []
    phase_buckets: dict[str, dict[str, list[float]]] = {}

    for offset in range(window):
        d_iso = (start_date + timedelta(days=offset)).isoformat()
        m = meals_by_day.get(d_iso)
        h = health_by_day.get(d_iso, {})

        eaten = round(m["calories"]) if m else None
        burned = h.get("total_burned")
        net = (eaten - burned) if (eaten is not None and burned is not None) else None

        record: dict[str, Any] = {
            "date": d_iso,
            "calories_eaten": eaten,
            "protein_g": round(m["protein_g"], 1) if m else None,
            "carbs_g": round(m["carbs_g"], 1) if m else None,
            "fat_g": round(m["fat_g"], 1) if m else None,
            "total_burned": burned,
            "active_burned": h.get("active_burned"),
            "bmr_burned": h.get("bmr_burned"),
            "net_balance": net,
            "resting_hr": h.get("resting_hr"),
            "sleep_hours": float(h["sleep_hours"]) if h.get("sleep_hours") is not None else None,
            "sleep_score": h.get("sleep_score"),
            "hrv_status": h.get("hrv_status"),
            "hrv_score": h.get("hrv_score"),
            "body_battery": h.get("body_battery"),
            "steps": h.get("steps"),
            "running_distance_km": float(h["running_distance_km"]) if h.get("running_distance_km") is not None else None,
            "cycle_day": h.get("cycle_day"),
            "cycle_phase": h.get("cycle_phase"),
            "days_until_period": h.get("days_until_period"),
            "vo2_max": float(h["vo2_max"]) if h.get("vo2_max") is not None else None,
            "fitness_age": float(h["fitness_age"]) if h.get("fitness_age") is not None else None,
            "weight_kg": float(h["weight_kg"]) if h.get("weight_kg") is not None else None,
            "bmi": float(h["bmi"]) if h.get("bmi") is not None else None,
            "body_fat_pct": float(h["body_fat_pct"]) if h.get("body_fat_pct") is not None else None,
            "muscle_mass_kg": float(h["muscle_mass_kg"]) if h.get("muscle_mass_kg") is not None else None,
            "bone_mass_kg": float(h["bone_mass_kg"]) if h.get("bone_mass_kg") is not None else None,
        }
        daily_records.append(record)

        phase = record["cycle_phase"]
        if phase:
            b = phase_buckets.setdefault(
                phase, {"resting_hr": [], "sleep_hours": [], "calories_eaten": [], "net_balance": []}
            )
            for key in b:
                if record[key] is not None:
                    b[key].append(record[key])

    def _avg(vals: list[float]) -> Optional[float]:
        return round(sum(vals) / len(vals), 1) if vals else None

    cycle_phase_summary = {
        phase: {
            "days": max(len(vals["resting_hr"]), len(vals["sleep_hours"]), len(vals["calories_eaten"]), 1),
            "avg_resting_hr": _avg(vals["resting_hr"]),
            "avg_sleep_hours": _avg(vals["sleep_hours"]),
            "avg_calories_eaten": _avg(vals["calories_eaten"]),
            "avg_net_balance": _avg(vals["net_balance"]),
        }
        for phase, vals in phase_buckets.items()
    }

    return {
        "window_days": window,
        "start_date": start_iso,
        "end_date": today.isoformat(),
        "cycle_phase_summary": cycle_phase_summary,
        "daily": daily_records,
    }