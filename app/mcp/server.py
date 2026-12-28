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
import re
import secrets
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable, Optional

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer
from supabase import Client

from app.integrations.garmin import get_today_garmin_stats

router = APIRouter()

ALLOWED_MEAL_TYPES = ("Breakfast", "Lunch", "Dinner", "Snack")
ALLOWED_FOOD_SOURCES = ("label", "usda", "user", "estimated")
# Trust order from lowest to highest for overwrite protection and ranking
SOURCE_TRUST_RANK = {"estimated": 0, "user": 1, "usda": 2, "label": 3}
ATWATER_ABS_TOLERANCE = 25  # kcal tolerance for rounding / small servings
ATWATER_REL_TOLERANCE = 0.20  # 20% tolerance for fiber, sugar alcohols, rounding
ALLOWED_SAMPLE_TYPES = ("Blood", "Urine", "Other")
ALLOWED_LAB_FLAGS = ("low", "normal", "high", "abnormal")
ALLOWED_SOURCE_LANGUAGES = ("en", "pt", "it", "other")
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

def _normalize_food_name(name: str) -> str:
    """Normalize a food name or alias for consistent matching."""
    return re.sub(r"\s+", " ", str(name or "").strip().lower())


def _check_atwater_consistency(
    calories: int, protein: float, carbs: float, fat: float
) -> Optional[str]:
    """Return a warning note if macros (4/4/9 kcal/g) diverge significantly from calories."""
    if protein == 0 and carbs == 0 and fat == 0:
        return None
    expected = round(protein * 4 + carbs * 4 + fat * 9)
    diff = abs(calories - expected)
    threshold = max(
        ATWATER_ABS_TOLERANCE,
        round(max(calories, expected, 1) * ATWATER_REL_TOLERANCE),
    )
    if diff > threshold:
        return (
            f"Note: macro calories ({protein}g P×4 + {carbs}g C×4 + {fat}g F×9 "
            f"≈ {expected} kcal) differ from {calories} kcal by {diff} kcal."
        )
    return None


def _match_food_score(row: dict[str, Any], norm_query: str) -> Optional[tuple[int, int, int, str]]:
    """Score a food_reference row against a normalized query (lower rank tuple is better)."""
    norm_name = _normalize_food_name(row.get("normalized_name") or row.get("name") or "")
    raw_aliases = row.get("aliases") or []
    aliases = [_normalize_food_name(a) for a in raw_aliases if _normalize_food_name(a)]

    if norm_query == norm_name or norm_query in aliases:
        match_tier = 0
    elif (
        (norm_query and norm_query in norm_name)
        or (norm_name and norm_name in norm_query)
        or any(norm_query in a or a in norm_query for a in aliases)
    ):
        match_tier = 1
    else:
        q_tokens = set(re.findall(r"[a-z0-9]+", norm_query))
        candidate_text = " ".join([norm_name, *aliases])
        c_tokens = set(re.findall(r"[a-z0-9]+", candidate_text))
        if not q_tokens or not (q_tokens & c_tokens):
            return None
        match_tier = 2

    verified_rank = 0 if row.get("verified") else 1
    source_rank = -SOURCE_TRUST_RANK.get(str(row.get("source") or "estimated"), 0)
    return (match_tier, verified_rank, source_rank, norm_name)


def _find_food_matches(
    supabase: Client, query: str, limit: int = 5
) -> tuple[list[dict[str, Any]], bool]:
    """
    Search food_reference for matching entries.
    Returns (matches, exact_match_found).
    """
    norm_query = _normalize_food_name(query)
    if not norm_query:
        return [], False

    res = supabase.table("food_reference").select("*").limit(500).execute()
    rows = res.data or []
    scored: list[tuple[tuple[int, int, int, str], dict[str, Any]]] = []
    for row in rows:
        score = _match_food_score(row, norm_query)
        if score is not None:
            scored.append((score, row))

    scored.sort(key=lambda item: item[0])
    exact = bool(scored and scored[0][0][0] == 0)
    return [row for _, row in scored[:limit]], exact


def _format_food_entry(row: dict[str, Any]) -> str:
    """Format a food_reference row for MCP text output."""
    serving_size = float(row.get("serving_size") or 1)
    serving_str = f"{serving_size:g} {row.get('serving_unit') or 'serving'}"
    source = row.get("source") or "estimated"
    verified_tag = " [verified]" if row.get("verified") else ""
    parts = [
        f"- [id={row.get('id')}] {row.get('name')} ({serving_str}): "
        f"{row.get('calories')} kcal, {row.get('protein') or 0}g P, "
        f"{row.get('carbs') or 0}g C, {row.get('fat') or 0}g F "
        f"| source={source}{verified_tag}"
    ]
    aliases = row.get("aliases") or []
    if aliases:
        parts.append(f"aliases={', '.join(aliases)}")
    notes = row.get("notes")
    if notes:
        parts.append(f"notes={notes}")
    return " | ".join(parts)


def _check_reference_mismatch(
    supabase: Client, food_name: str, calories: int
) -> Optional[str]:
    """Warn if an exact food_reference entry exists with noticeably different calories."""
    try:
        matches, exact = _find_food_matches(supabase, food_name, limit=1)
    except Exception:
        # Don't break log_meal if food_reference hasn't been created yet
        return None
    if not exact or not matches:
        return None
    ref = matches[0]
    ref_cal = int(ref.get("calories") or 0)
    diff = abs(calories - ref_cal)
    threshold = max(10, round(max(ref_cal, 1) * 0.10))
    if diff > threshold:
        serving_size = float(ref.get("serving_size") or 1)
        verified_tag = " [verified]" if ref.get("verified") else ""
        return (
            f"Note: '{ref.get('name')}' has a reference entry "
            f"({ref_cal} kcal per {serving_size:g} {ref.get('serving_unit') or 'serving'}, "
            f"{ref.get('protein') or 0}g P, {ref.get('carbs') or 0}g C, {ref.get('fat') or 0}g F, "
            f"source={ref.get('source') or 'estimated'}{verified_tag}). "
            f"Logged {calories} kcal."
        )
    return None


MCP_TOOLS = [
    {
        "name": "lookup_food",
        "description": (
            "Look up canonical calories and macros for a food in the personal "
            "food_reference table. Always call this before log_meal so repeated "
            "foods use consistent values (scale by serving size if needed)."
            "If the food is not in the food_reference table add it by calling the"
            "save_food_reference tool before completing your job."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Food name or alias to search for.",
                },
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 20,
                    "default": 5,
                    "description": "Maximum number of matching entries to return.",
                },
            },
            "required": ["query"],
        },
    },
    {
        "name": "save_food_reference",
        "description": (
            "Save or update a canonical food entry in the personal food_reference "
            "lookup table for consistent future logging. Source trust hierarchy "
            "(highest to lowest): 'label' (package nutrition label), 'usda' (official "
            "nutrition database), 'user' (user-verified/weighed portion), 'estimated' "
            "(AI estimate fallback). Higher-trust or verified entries are protected "
            "from being downgraded unless overwrite=true."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "name": {
                    "type": "string",
                    "description": "Canonical food name (e.g., 'Fage 0% Greek yogurt').",
                },
                "serving_size": {
                    "type": "number",
                    "exclusiveMinimum": 0,
                    "default": 1,
                    "description": "Reference serving size quantity (defaults to 1).",
                },
                "serving_unit": {
                    "type": "string",
                    "default": "serving",
                    "description": "Unit for serving_size (e.g., 'g', 'ml', 'slice', 'egg', 'serving').",
                },
                "calories": {
                    "type": "integer",
                    "minimum": 0,
                    "description": "Calories (kcal) per reference serving.",
                },
                "protein": {
                    "type": "number",
                    "minimum": 0,
                    "default": 0,
                    "description": "Protein in grams per reference serving.",
                },
                "carbs": {
                    "type": "number",
                    "minimum": 0,
                    "default": 0,
                    "description": "Carbohydrates in grams per reference serving.",
                },
                "fat": {
                    "type": "number",
                    "minimum": 0,
                    "default": 0,
                    "description": "Fat in grams per reference serving.",
                },
                "source": {
                    "type": "string",
                    "enum": list(ALLOWED_FOOD_SOURCES),
                    "default": "estimated",
                    "description": "Data source: 'label', 'usda', 'user', or 'estimated'.",
                },
                "verified": {
                    "type": "boolean",
                    "description": "Whether this entry is verified (defaults to true for label/usda/user, false for estimated).",
                },
                "aliases": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional alternative names for matching.",
                },
                "notes": {
                    "type": "string",
                    "description": "Optional preparation or brand notes.",
                },
                "overwrite": {
                    "type": "boolean",
                    "default": False,
                    "description": "Set true to explicitly overwrite a higher-trust or verified entry.",
                },
            },
            "required": ["name", "calories"],
        },
    },
    {
        "name": "log_meal",
        "description": (
            "Log a meal for today into the Calorie Tracker. Call lookup_food first "
            "to reuse consistent calories and macros for known foods."
        ),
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
            "Return daily nutrition totals (and optionally individual meals) alongside "
            "Garmin recovery, activity, body composition, and menstrual cycle metrics "
            "for the last N days (default: 14, no upper cap). Use this to analyze diet, "
            "calorie intake, macros, running distance, sleep, resting heart rate, HRV, "
            "body battery, VO2 max, fitness age, weight/body composition, and cycle phase."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "days": {
                    "type": "integer",
                    "description": "Number of past days to retrieve including today (default 14, >= 1).",
                    "minimum": 1,
                    "default": 14,
                },
                "include_meals": {
                    "type": "boolean",
                    "default": False,
                    "description": "If true, also include individual logged meals for each day.",
                },
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "log_lab_results",
        "description": (
            "Batch-insert or update blood and urine lab test results extracted from a PDF, "
            "document, or photo (e.g., from Google Drive). "
            "IMPORTANT normalization rules: "
            "(1) Always translate marker_name and qualitative value_text into standardized English "
            "(e.g., 'Hemoglobina'/'Emoglobina' -> 'Hemoglobin', 'Ferritina' -> 'Ferritin', 'Negativo' -> 'Negative'). "
            "(2) Preserve the exact original label from the report in original_name and set source_language ('en', 'pt', 'it', or 'other'). "
            "(3) Store the lab-printed value and unit as-is (do NOT convert units); convert decimal commas like '12,4' to 12.4 for value_numeric/ref_low/ref_high. "
            "(4) For qualitative or censored results (e.g., 'Negative', 'Clear', '< 0.5'), store them in value_text and leave value_numeric null. "
            "(5) Set source_file to the exact filename so re-importing the same report updates rows cleanly instead of duplicating them."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "test_date": {
                    "type": "string",
                    "description": "Date the sample was collected/tested in YYYY-MM-DD format.",
                },
                "sample_type": {
                    "type": "string",
                    "enum": list(ALLOWED_SAMPLE_TYPES),
                    "description": "Sample type: Blood, Urine, or Other.",
                },
                "source_file": {
                    "type": "string",
                    "default": "",
                    "description": "Original filename in Google Drive (used for deduplication on re-import).",
                },
                "source_drive_id": {
                    "type": "string",
                    "description": "Optional Google Drive file ID for linking back to the source document.",
                },
                "source_language": {
                    "type": "string",
                    "enum": list(ALLOWED_SOURCE_LANGUAGES),
                    "description": "Language of the original report: en, pt, it, or other.",
                },
                "results": {
                    "type": "array",
                    "minItems": 1,
                    "description": "List of individual biomarker measurements extracted from the report.",
                    "items": {
                        "type": "object",
                        "properties": {
                            "marker_name": {
                                "type": "string",
                                "description": "Standardized English biomarker name (e.g., 'Ferritin', 'TSH', 'Hemoglobin').",
                            },
                            "original_name": {
                                "type": "string",
                                "description": "Exact label as printed on the report (PT/EN/IT).",
                            },
                            "panel": {
                                "type": "string",
                                "description": "Optional panel/section name in English (e.g., 'CBC', 'Lipid Panel', 'Thyroid', 'Urinalysis', 'Hormones').",
                            },
                            "value_numeric": {
                                "type": "number",
                                "description": "Numeric result as printed (decimal dot, e.g., 12.4). Omit/null for qualitative results.",
                            },
                            "value_text": {
                                "type": "string",
                                "description": "Qualitative or raw text result in English (e.g., 'Negative', 'Clear', '< 0.5').",
                            },
                            "unit": {
                                "type": "string",
                                "description": "Unit exactly as printed (e.g., 'g/dL', 'ng/mL', 'mg/dL').",
                            },
                            "ref_low": {
                                "type": "number",
                                "description": "Lower bound of numeric reference range, if provided.",
                            },
                            "ref_high": {
                                "type": "number",
                                "description": "Upper bound of numeric reference range, if provided.",
                            },
                            "ref_text": {
                                "type": "string",
                                "description": "Full reference range text as printed (or translated if qualitative/phase-specific).",
                            },
                            "flag": {
                                "type": "string",
                                "enum": list(ALLOWED_LAB_FLAGS),
                                "description": "Optional flag: low, normal, high, or abnormal. Auto-computed from ref_low/ref_high if omitted.",
                            },
                            "notes": {
                                "type": "string",
                                "description": "Optional notes (e.g., fasting state, cycle phase, lab comment).",
                            },
                        },
                        "required": ["marker_name"],
                    },
                },
            },
            "required": ["test_date", "sample_type", "results"],
        },
    },
    {
        "name": "get_lab_results",
        "description": (
            "Query stored blood and urine lab test results from Supabase. "
            "Use this to check latest biomarkers, track trends across multiple test dates, "
            "find abnormal/flagged values, or cross-reference labs with nutrition and Garmin data. "
            "Note: units are stored as printed on each source report, so convert units when comparing across labs."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "marker_name": {
                    "type": "string",
                    "description": "Optional case-insensitive substring filter on English marker_name (e.g., 'ferritin', 'tsh').",
                },
                "sample_type": {
                    "type": "string",
                    "enum": list(ALLOWED_SAMPLE_TYPES),
                    "description": "Optional filter: Blood, Urine, or Other.",
                },
                "start_date": {
                    "type": "string",
                    "description": "Optional start date filter (YYYY-MM-DD, inclusive).",
                },
                "end_date": {
                    "type": "string",
                    "description": "Optional end date filter (YYYY-MM-DD, inclusive).",
                },
                "flagged_only": {
                    "type": "boolean",
                    "default": False,
                    "description": "If true, return only results flagged low, high, or abnormal.",
                },
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 500,
                    "default": 100,
                    "description": "Maximum number of rows to return (default 100, max 500).",
                },
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "delete_lab_result",
        "description": (
            "Delete either a single lab result by result_id, or all lab results matching "
            "a source_file (useful before re-importing a corrected report)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "result_id": {
                    "type": "integer",
                    "description": "The numeric ID of a single lab result row to delete.",
                },
                "source_file": {
                    "type": "string",
                    "description": "Delete all rows imported from this exact source_file name.",
                },
            },
        },
    },
]


def _parse_optional_float(val: Any) -> Optional[float]:
    """Parse an optional numeric value, accepting decimal commas like '12,4'."""
    if val is None or val == "":
        return None
    if isinstance(val, bool):
        raise ValueError("Boolean is not a valid number.")
    if isinstance(val, (int, float)):
        return float(val)
    text = str(val).strip()
    if not text:
        return None
    # Handle European decimal comma when no dot is present
    if "," in text and "." not in text:
        text = text.replace(",", ".")
    return float(text)


def _validate_iso_date(val: Any) -> Optional[str]:
    """Return canonical YYYY-MM-DD string if valid, else None."""
    if not val:
        return None
    text = str(val).strip()[:10]
    try:
        return date.fromisoformat(text).isoformat()
    except ValueError:
        return None


def _infer_lab_flag(
    value_numeric: Optional[float],
    ref_low: Optional[float],
    ref_high: Optional[float],
) -> Optional[str]:
    """Infer low/normal/high when a numeric value and at least one bound exist."""
    if value_numeric is None or (ref_low is None and ref_high is None):
        return None
    if ref_low is not None and value_numeric < ref_low:
        return "low"
    if ref_high is not None and value_numeric > ref_high:
        return "high"
    return "normal"


def _run_mcp_tool(name: str, args: dict[str, Any]) -> tuple[str, bool]:
    """Execute an MCP tool and return (text_output, is_error)."""
    supabase = _get_supabase()
    if supabase is None:
        return "Supabase is not configured on the server.", True

    today_iso = date.today().isoformat()

    if name == "lookup_food":
        query = str(args.get("query", "")).strip()
        if not query:
            return "Invalid arguments. query must be non-empty.", True
        try:
            limit = max(1, min(20, int(args.get("limit", 5) or 5)))
        except (TypeError, ValueError):
            return "Invalid limit parameter.", True
        matches, exact = _find_food_matches(supabase, query, limit=limit)
        if not matches:
            return (
                f"No reference entries found for '{query}'. "
                "You can save one with save_food_reference "
                "(use source='estimated' unless based on a nutrition label, USDA, or user-verified portion).",
                False,
            )
        header = (
            f"Found {len(matches)} reference match(es) for '{query}'"
            + (" (exact match):" if exact else ":")
        )
        return "\n".join([header, *(_format_food_entry(r) for r in matches)]), False

    if name == "save_food_reference":
        food_name = str(args.get("name", "")).strip()
        norm_name = _normalize_food_name(food_name)
        serving_unit = str(args.get("serving_unit", "serving") or "serving").strip() or "serving"
        source = str(args.get("source", "estimated") or "estimated").strip().lower()
        overwrite = bool(args.get("overwrite", False))
        notes = args.get("notes")
        notes_clean = str(notes).strip() if notes is not None and str(notes).strip() else None
        raw_aliases = args.get("aliases") or []
        if not isinstance(raw_aliases, list):
            return "Invalid arguments. aliases must be an array of strings.", True
        aliases = sorted(
            {
                re.sub(r"\s+", " ", str(a).strip())
                for a in raw_aliases
                if str(a).strip() and _normalize_food_name(str(a)) != norm_name
            }
        )

        try:
            serving_size = float(args.get("serving_size", 1) if args.get("serving_size") is not None else 1)
            calories = int(args.get("calories", -1))
            protein = round(float(args.get("protein", 0) or 0), 1)
            carbs = round(float(args.get("carbs", 0) or 0), 1)
            fat = round(float(args.get("fat", 0) or 0), 1)
        except (TypeError, ValueError):
            return "Invalid numeric value for serving_size, calories, or macros.", True

        if (
            not food_name
            or serving_size <= 0
            or calories < 0
            or protein < 0
            or carbs < 0
            or fat < 0
            or source not in ALLOWED_FOOD_SOURCES
        ):
            return (
                f"Invalid arguments. name non-empty, serving_size > 0, calories/macros >= 0, "
                f"source must be one of {ALLOWED_FOOD_SOURCES}.",
                True,
            )

        if "verified" in args and args.get("verified") is not None:
            verified = bool(args.get("verified"))
        else:
            verified = source != "estimated"

        existing_res = (
            supabase.table("food_reference")
            .select("*")
            .eq("normalized_name", norm_name)
            .limit(1)
            .execute()
        )
        existing_rows = existing_res.data or []
        existing = existing_rows[0] if existing_rows else None

        if existing and not overwrite:
            existing_source = str(existing.get("source") or "estimated")
            existing_verified = bool(existing.get("verified"))
            existing_rank = SOURCE_TRUST_RANK.get(existing_source, 0)
            new_rank = SOURCE_TRUST_RANK.get(source, 0)
            if (existing_verified and not verified) or new_rank < existing_rank:
                return (
                    f"Refused to downgrade existing reference entry for '{existing.get('name')}' "
                    f"(source={existing_source}{' [verified]' if existing_verified else ''}) "
                    f"with lower-trust data (source={source}{' [verified]' if verified else ''}). "
                    "Pass overwrite=true to force an update.\n"
                    + _format_food_entry(existing),
                    True,
                )

        payload = {
            "name": food_name,
            "normalized_name": norm_name,
            "aliases": aliases,
            "serving_size": serving_size,
            "serving_unit": serving_unit,
            "calories": calories,
            "protein": protein,
            "carbs": carbs,
            "fat": fat,
            "source": source,
            "verified": verified,
            "notes": notes_clean,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        res = (
            supabase.table("food_reference")
            .upsert(payload, on_conflict="normalized_name")
            .execute()
        )
        saved = (res.data or [payload])[0]
        action = "Updated" if existing else "Saved"
        lines = [f"{action} food reference:", _format_food_entry(saved)]
        atwater_note = _check_atwater_consistency(calories, protein, carbs, fat)
        if atwater_note:
            lines.append(atwater_note)
        return "\n".join(lines), False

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
        lines = [
            f"Logged {meal_type}: {food_name} "
            f"({calories} kcal, {protein}g P, {carbs}g C, {fat}g F) [id={row.get('id')}]."
        ]
        atwater_note = _check_atwater_consistency(calories, protein, carbs, fat)
        if atwater_note:
            lines.append(atwater_note)
        ref_note = _check_reference_mismatch(supabase, food_name, calories)
        if ref_note:
            lines.append(ref_note)
        return "\n".join(lines), False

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
        include_meals = bool(args.get("include_meals", False))
        result = get_health_and_nutrition_history(days=days, include_meals=include_meals)
        if "error" in result:
            return str(result["error"]), True
        return json.dumps(result, indent=2), False

    if name == "log_lab_results":
        test_date = _validate_iso_date(args.get("test_date"))
        sample_type = str(args.get("sample_type", "")).strip()
        source_file = str(args.get("source_file", "") or "").strip()
        source_drive_id = str(args.get("source_drive_id", "") or "").strip() or None
        source_language_raw = args.get("source_language")
        source_language = str(source_language_raw).strip().lower() if source_language_raw else None
        raw_results = args.get("results")

        if not test_date:
            return "Invalid test_date. Expected YYYY-MM-DD.", True
        if sample_type not in ALLOWED_SAMPLE_TYPES:
            return f"Invalid sample_type. Must be one of {ALLOWED_SAMPLE_TYPES}.", True
        if source_language is not None and source_language not in ALLOWED_SOURCE_LANGUAGES:
            return f"Invalid source_language. Must be one of {ALLOWED_SOURCE_LANGUAGES}.", True
        if not isinstance(raw_results, list) or not raw_results:
            return "results must be a non-empty array of biomarker objects.", True

        rows_to_upsert: list[dict[str, Any]] = []
        for idx, item in enumerate(raw_results, start=1):
            if not isinstance(item, dict):
                return f"Result #{idx} must be an object.", True
            marker_name = str(item.get("marker_name", "") or "").strip()
            if not marker_name:
                return f"Result #{idx} is missing marker_name.", True

            try:
                value_numeric = _parse_optional_float(item.get("value_numeric"))
                ref_low = _parse_optional_float(item.get("ref_low"))
                ref_high = _parse_optional_float(item.get("ref_high"))
            except (TypeError, ValueError) as exc:
                return f"Result #{idx} ({marker_name}) has invalid numeric value: {exc}", True

            value_text_raw = item.get("value_text")
            value_text = str(value_text_raw).strip() if value_text_raw is not None and str(value_text_raw).strip() else None
            if value_numeric is None and value_text is None:
                return f"Result #{idx} ({marker_name}) must include value_numeric or value_text.", True

            flag_raw = item.get("flag")
            flag = str(flag_raw).strip().lower() if flag_raw else None
            if flag is not None and flag not in ALLOWED_LAB_FLAGS:
                return f"Result #{idx} ({marker_name}) has invalid flag '{flag}'. Must be one of {ALLOWED_LAB_FLAGS}.", True
            if flag is None:
                flag = _infer_lab_flag(value_numeric, ref_low, ref_high)

            rows_to_upsert.append(
                {
                    "test_date": test_date,
                    "sample_type": sample_type,
                    "panel": str(item.get("panel", "") or "").strip() or None,
                    "marker_name": marker_name,
                    "original_name": str(item.get("original_name", "") or "").strip() or None,
                    "value_numeric": value_numeric,
                    "value_text": value_text,
                    "unit": str(item.get("unit", "") or "").strip() or None,
                    "ref_low": ref_low,
                    "ref_high": ref_high,
                    "ref_text": str(item.get("ref_text", "") or "").strip() or None,
                    "flag": flag,
                    "source_language": source_language,
                    "source_file": source_file,
                    "source_drive_id": source_drive_id,
                    "notes": str(item.get("notes", "") or "").strip() or None,
                }
            )

        res = (
            supabase.table("lab_results")
            .upsert(rows_to_upsert, on_conflict="test_date,sample_type,marker_name,source_file")
            .execute()
        )
        saved = res.data or rows_to_upsert
        flagged_count = sum(1 for r in saved if r.get("flag") in ("low", "high", "abnormal"))
        source_label = f" from '{source_file}'" if source_file else ""
        return (
            f"Saved {len(saved)} {sample_type.lower()} lab result(s) for {test_date}{source_label} "
            f"({flagged_count} flagged outside normal range).",
            False,
        )

    if name == "get_lab_results":
        marker_filter = str(args.get("marker_name", "") or "").strip()
        sample_type_raw = args.get("sample_type")
        sample_type = str(sample_type_raw).strip() if sample_type_raw else None
        start_date_raw = args.get("start_date")
        end_date_raw = args.get("end_date")
        flagged_only = bool(args.get("flagged_only", False))
        try:
            limit = max(1, min(500, int(args.get("limit", 100) or 100)))
        except (TypeError, ValueError):
            return "Invalid limit parameter.", True

        if sample_type is not None and sample_type not in ALLOWED_SAMPLE_TYPES:
            return f"Invalid sample_type. Must be one of {ALLOWED_SAMPLE_TYPES}.", True
        start_date = _validate_iso_date(start_date_raw) if start_date_raw else None
        end_date = _validate_iso_date(end_date_raw) if end_date_raw else None
        if start_date_raw and not start_date:
            return "Invalid start_date. Expected YYYY-MM-DD.", True
        if end_date_raw and not end_date:
            return "Invalid end_date. Expected YYYY-MM-DD.", True

        query = supabase.table("lab_results").select("*")
        if marker_filter:
            query = query.ilike("marker_name", f"%{marker_filter}%")
        if sample_type:
            query = query.eq("sample_type", sample_type)
        if start_date:
            query = query.gte("test_date", start_date)
        if end_date:
            query = query.lte("test_date", end_date)
        if flagged_only:
            query = query.in_("flag", ["low", "high", "abnormal"])

        res = (
            query.order("test_date", desc=True)
            .order("sample_type", desc=False)
            .order("panel", desc=False)
            .order("marker_name", desc=False)
            .limit(limit)
            .execute()
        )
        rows = res.data or []
        return json.dumps({"count": len(rows), "results": rows}, indent=2, default=str), False

    if name == "delete_lab_result":
        result_id_raw = args.get("result_id")
        source_file = str(args.get("source_file", "") or "").strip()

        if result_id_raw is not None:
            try:
                result_id = int(result_id_raw)
            except (TypeError, ValueError):
                return "Invalid result_id.", True
            supabase.table("lab_results").delete().eq("id", result_id).execute()
            return f"Deleted lab result id={result_id}.", False

        if source_file:
            res = supabase.table("lab_results").delete().eq("source_file", source_file).execute()
            deleted_count = len(res.data or [])
            return f"Deleted {deleted_count} lab result(s) for source_file='{source_file}'.", False

        return "Provide either result_id or source_file to delete.", True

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


def get_health_and_nutrition_history(days: int = 14, include_meals: bool = False) -> dict[str, Any]:
    """
    Return daily nutrition totals (and optionally individual meals) alongside
    Garmin recovery, activity, body composition, and menstrual cycle metrics
    for the last `days` days (default: 14, no upper cap).
    """
    window = max(1, int(days))
    today = date.today()
    start_date = today - timedelta(days=window - 1)
    start_iso = start_date.isoformat()

    supabase = _get_supabase()
    if not supabase:
        return {"error": "Supabase client is not configured."}

    try:
        meal_cols = (
            "id, date, meal_type, food_name, calories, protein, carbs, fat"
            if include_meals
            else "date, calories, protein, carbs, fat"
        )
        meals_res = (
            supabase.table("meals")
            .select(meal_cols)
            .gte("date", start_iso)
            .order("date", desc=False)
            .order("id", desc=False)
            .limit(10000)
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
            .limit(5000)
            .execute()
        )
        health_rows = health_res.data or []
    except Exception:
        # Gracefully fall back to meals only if the table isn't populated yet
        health_rows = []

    # Aggregate meals by date
    meals_by_day: dict[str, dict[str, Any]] = {}
    for row in meals_rows:
        d = str(row.get("date"))
        bucket = meals_by_day.setdefault(
            d,
            {"calories": 0.0, "protein_g": 0.0, "carbs_g": 0.0, "fat_g": 0.0, "items": []},
        )
        bucket["calories"] += float(row.get("calories") or 0)
        bucket["protein_g"] += float(row.get("protein") or 0)
        bucket["carbs_g"] += float(row.get("carbs") or 0)
        bucket["fat_g"] += float(row.get("fat") or 0)
        if include_meals:
            bucket["items"].append(
                {
                    "id": row.get("id"),
                    "meal_type": row.get("meal_type"),
                    "food_name": row.get("food_name"),
                    "calories": int(row.get("calories") or 0),
                    "protein_g": round(float(row.get("protein") or 0), 1),
                    "carbs_g": round(float(row.get("carbs") or 0), 1),
                    "fat_g": round(float(row.get("fat") or 0), 1),
                }
            )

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
        if include_meals:
            record["meals"] = m["items"] if m else []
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