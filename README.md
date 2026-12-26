# Simple Calorie & Macro Tracker

A free, personal, mobile-first calorie and macronutrient tracker designed to run as an installable phone web app (PWA) and connect directly to the **Gemini** mobile app and **Garmin Connect**.

### What This App Does
- **Daily Calorie & Macro Tracking:** Log meals (`Breakfast`, `Lunch`, `Dinner`, `Snack`) with calories, protein, carbs, and fat, and track progress against your daily calorie goal (`DAILY_CALORIE_TARGET`).
- **Canonical Food Reference Lookup (`food_reference`):** Stores verified nutrition entries with aliases and a source trust hierarchy (`label` > `usda` > `user` > `estimated`) so repeated foods always log with consistent calories and macros.
- **Visual Insights & Trends (`/trends`):** Includes a **Macros Breakdown** SVG doughnut chart (`protein`, `carbs`, `fat` %) on the home view, plus a dedicated `/trends` page with 7-day and 30-day charts for nutrition (Protein/Calories toggle), sleep, and Garmin health metrics.
- **Blood & Urine Lab Tests (`/labs`):** Tracks lab results extracted from Google Drive reports (PDFs, docs, or photos in English, Portuguese, or Italian), normalized to English markers with reference ranges, flags (`low`/`normal`/`high`/`abnormal`), and filterable views by sample type, panel, or marker.
- **Garmin Connect Sync:** Pulls daily calories burned (total, active, resting), sleep, resting HR, HRV, Body Battery, steps, running distance, cycle tracking, VO2 max, fitness age, and body composition metrics into `daily_health_metrics` so you can see your **Net calories** (`eaten - burned`) and long-term trends.
- **Gemini App Integration (MCP):** Exposes an OAuth 2.0 + MCP server (`/mcp`) so you can tell the Gemini app on your phone *"Log 2 eggs and toast for breakfast"*, *"Analyze my nutrition and sleep patterns over the last 30 days"*, or *"Extract all blood and urine test results in English and save them"*.
- **Simple PIN Security:** Protected by `APP_PIN` both in the browser (`SessionMiddleware`) and when linking Gemini via OAuth 2.0 (PKCE).

---

## Tools & Stack Used

| Tool / Library | Role in the Project |
| :--- | :--- |
| **Python & FastAPI** | Web backend, HTML rendering, OAuth 2.0 (PKCE), and `/mcp` server (`app/main.py`, `app/mcp/server.py`, root `main.py` shim) |
| **Jinja2, Tailwind CSS & SVG** | Mobile-friendly UI, PWA manifest, macro doughnut chart, 7d/30d trends, and lab results views (`templates/index.html`, `templates/trends.html`, `templates/labs.html`) |
| **Supabase (PostgreSQL)** | Cloud database storing `meals`, `daily_health_metrics`, `food_reference`, and `lab_results` via the official `supabase` HTTPS Python client |
| **Render** | Free cloud ASGI hosting (`uvicorn`) with automatic deploys from GitHub |
| **Garmin Connect (`garminconnect`)** | Reads daily burned calories, sleep, HR/HRV, Body Battery, steps, running, cycle, and body composition metrics (`app/integrations/garmin.py`, `scripts/backfill_garmin.py`) |
| **Gemini App (MCP Connector)** | Natural-language meal logging, food reference lookup, health/nutrition history analysis, and lab report extraction |
| **`itsdangerous` & `python-dotenv`** | Signed session cookies, stateless OAuth tokens, and `.env` configuration |

---

## How the Pieces Connect

```mermaid
flowchart LR
    Phone["Phone Browser / PWA"] -->|"PIN Login, /, /trends, /labs (HTTPS)"| App["FastAPI App on Render"]
    Drive["Google Drive (Lab PDFs / Photos)"] -->|"Attached in Gemini"| Gemini["Gemini Mobile & Web App"]
    Gemini -->|"OAuth 2.0 PKCE + MCP (/mcp)"| App
    App -->|"garminconnect (5-min cache)"| Garmin["Garmin Connect"]
    Backfill["scripts/backfill_garmin.py"] -->|"Historical Sync"| Garmin
    Backfill -->|"Upsert"| HealthDB
    App -->|"HTTPS API (sb_secret_...)"| MealsDB[("Supabase: meals")]
    App -->|"HTTPS API (sb_secret_...)"| FoodDB[("Supabase: food_reference")]
    App -->|"HTTPS API (sb_secret_...)"| HealthDB[("Supabase: daily_health_metrics")]
    App -->|"HTTPS API (sb_secret_...)"| LabsDB[("Supabase: lab_results")]
```

---

## 1. Manual Setup Steps

### Step 1: Create the Database Tables in Supabase
1. Log in to your [Supabase Dashboard](https://supabase.com/dashboard) and open your project.
2. Go to **SQL Editor** → **New Query**.
3. Copy the contents of [`schema.sql`](schema.sql) into the editor and click **Run**. This creates all four tables: `meals`, `daily_health_metrics`, `food_reference`, and `lab_results`.

### Step 2: Configure Row Level Security (RLS)
Because this app talks to Supabase **only from your Python backend** (never directly from the browser), you have two options:

- **Recommended: Enable RLS + use a Secret key (`sb_secret_...`)**
  1. [`schema.sql`](schema.sql) already enables RLS on `meals`, `food_reference`, and `lab_results`, and grants table/sequence permissions to `service_role`.
  2. Do **not** add any public policies for the publishable (`sb_publishable_...`) key.
  3. In **Project Settings** → **API Keys** → **Publishable and secret API keys**, copy a **Secret key** (`sb_secret_...`, which replaces the legacy `service_role` key) for `SUPABASE_KEY`.
  - *Why:* A `sb_secret_...` key bypasses RLS on your Python backend (and is blocked by Supabase if ever sent from a browser), while RLS blocks any direct public/browser access using a `sb_publishable_...` key.

- **Alternative (for quick testing only): Disable RLS + use a Publishable key (`sb_publishable_...`)**
  - Leave RLS disabled on the tables and use your **Publishable key** (`sb_publishable_...`, which replaces the legacy `anon` key). (If you enable RLS without adding a policy and use a publishable key, Supabase will block all reads and writes.)

### Step 3: Set Up Your Local `.env` File
1. Copy the example environment file:
   ```bash
   cp .env.example .env
   ```
2. Open `.env` and fill in your values:
   - `SUPABASE_URL` — Found in **Project Settings** → **Data API** (or **API Keys**) → *Project URL*.
   - `SUPABASE_KEY` — Your **Secret key** (`sb_secret_...`, recommended with RLS enabled) or **Publishable key** (`sb_publishable_...`, if RLS is disabled).
   - `APP_PIN` — Any PIN you want to use to unlock the app (e.g., `4829`).
   - `SECRET_KEY` — Any long random string used to sign login session cookies.
   - `DAILY_CALORIE_TARGET` — Optional daily calorie goal (defaults to `2000` if omitted).
   - `GARMIN_EMAIL` & `GARMIN_PASSWORD` — Optional Garmin Connect credentials to show today's calories burned and net balance *(note: works best on accounts without 2FA/MFA)*.

You can use this code to generate the SECRET_KEY:

```bash
python3 -c "import secrets; print(secrets.token_hex(32))"
```

> **Important:** Never commit `.env` to Git. It is already listed in `.gitignore`.

### Step 4: Run the App Locally
Activate the virtual environment and start the development server:
```bash
source .venv/bin/activate
uvicorn main:app --reload
```
Open `http://127.0.0.1:8000` in your browser and enter your `APP_PIN`.

### Step 5: Deploy for Free on Render (No Credit Card Required)
Render is the easiest zero-cost option because it **does not ask for a credit card** (Koyeb requires a card for verification). Note that Render's free tier spins down after 15 minutes of inactivity, so the first load after a break takes ~50–60 seconds to wake up.

1. **Push your code to GitHub** (`.env` and `.venv/` are already ignored by `.gitignore`).
2. Go to [render.com](https://render.com) and **Sign Up / Log In with GitHub**.
3. Click **New +** → **Web Service**.
4. Select your `my-fitness-free-app` GitHub repository and click **Connect**.
5. Fill in the service settings:
   - **Name:** `calorie-tracker` (or any name you like)
   - **Region:** Pick the one closest to you (and ideally closest to your Supabase region)
   - **Branch:** `main`
   - **Runtime:** `Python 3`
   - **Build Command:** `pip install -r requirements.txt`
   - **Start Command:** `uvicorn main:app --host 0.0.0.0 --port $PORT`
   - **Instance Type:** Select **Free** (`$0/month`)
6. Scroll down to **Environment Variables**, click **Add Environment Variable**, and add each key from your `.env` file:
   - `SUPABASE_URL`
   - `SUPABASE_KEY`
   - `APP_PIN`
   - `SECRET_KEY`
   - `DAILY_CALORIE_TARGET` *(optional, defaults to `2000`)*
   - `GARMIN_EMAIL` & `GARMIN_PASSWORD` *(optional, for Garmin burned calories)*
7. Click **Deploy Web Service** and wait 1–2 minutes for the build to finish.
8. Open the `https://<your-app>.onrender.com` URL shown at the top of the dashboard on your phone, then use **Share → Add to Home Screen** (iOS) or **Menu (`⋮`) → Add to Home screen → Install** (Android Chrome; enabled by [`static/manifest.json`](static/manifest.json)).

### Step 6: Connect the Gemini App (MCP Custom Connector)
1. Open **[gemini.google.com](https://gemini.google.com)** on a desktop browser and go to **Connectors** → **`+ Custom`**.
2. Enter your **MCP Server URL**:
   ```text
   https://<your-app>.onrender.com/mcp
   ```
3. Leave **Additional settings (Client ID / Client secret)** blank (Dynamic Client Registration is handled automatically) and click **Next**.
4. When the authorization popup appears, enter your **`APP_PIN`** and click **Authorize Access**.
5. You can now ask the Gemini app on your phone things like:
   - *"Log 2 scrambled eggs and toast for breakfast, 320 calories and 18g protein"*
   - *"What's my calorie balance today?"*
   - *"Delete that snack I just logged"*

---

## 2. Logic & Architecture Behind the App

### Why FastAPI + Server-Side Templates (Jinja2)
- Instead of building a separate React/Vue frontend and calling Supabase from the browser, FastAPI renders HTML directly on the server using [`templates/index.html`](templates/index.html).
- This keeps the codebase focused and lightweight with zero JavaScript build steps.
- Code is organized into a clean package hierarchy (`app/main.py`, `app/integrations/garmin.py`, `app/mcp/server.py`, and `scripts/backfill_garmin.py`), while a thin root [`main.py`](main.py) re-exports `app` so `uvicorn main:app` continues to work on Render and locally.
- Tailwind CSS is loaded via CDN so styling works out of the box and stays responsive on mobile screens.

### Why the Official `supabase` Python Client (HTTPS API)
- Free cloud hosts and local machines sometimes have IPv6 or firewall quirks with direct PostgreSQL connections (`psycopg2`).
- The `supabase` Python client communicates over standard **HTTPS** (`443`), so it behaves identically on your laptop and on Render/Koyeb.

### How PIN Security & Sessions Work
- `SessionMiddleware` (from Starlette, backed by `itsdangerous` and your `SECRET_KEY`) stores a small, cryptographically signed cookie in your browser.
- When you visit `GET /`, `is_authenticated(request)` checks `request.session.get("authenticated")`:
  - If `False`, it renders only the PIN lock screen.
  - When you submit `POST /login`, `hmac.compare_digest` compares your input against `APP_PIN` in constant time; if it matches, `request.session["authenticated"] = True` is saved in the signed cookie.
  - `POST /add` and `POST /delete/{meal_id}` also check `is_authenticated(request)` before touching Supabase, so unauthenticated requests cannot add or delete meals.
  - `POST /logout` clears the session cookie.

### How RLS Interacts with This Architecture
- **RLS (Row Level Security)** is Supabase's Postgres-level access control for direct client connections (like a frontend app talking to Supabase with a `sb_publishable_...` key).
- In this app, **the browser never talks to Supabase**—only FastAPI does.
- Enabling RLS with no public policies locks down the public API, while giving FastAPI a **Secret key** (`sb_secret_...`) lets your backend read and write `meals` only after the user passes your `APP_PIN` check.

### Daily Totals, Garmin Burned & Progress Calculation
- On `GET /`, FastAPI queries `meals` filtered by `date = date.today().isoformat()`, ordered newest-first (`id` descending).
- It sums `calories` and `protein` in Python, computes the percentage against `DAILY_CALORIE_TARGET`, clamps the CSS progress bar width between `0%` and `100%` (turning red if you go over target), and passes everything into the template.
- If `GARMIN_EMAIL` and `GARMIN_PASSWORD` are set, [`app/integrations/garmin.py`](app/integrations/garmin.py) fetches today's `totalKilocalories`, `activeKilocalories`, and `bmrKilocalories` from Garmin Connect using `garminconnect`. (Garmin doesn't offer a public personal API to push food calories *into* Garmin, so pulling burned calories *into* this app gives you a single dashboard.) Results are cached in memory for 5 minutes (with OAuth tokens saved in `/tmp/garmin_tokens`) and can be refreshed anytime via `↻ Sync` (`/?refresh_garmin=1`). A second dynamic progress bar compares calories eaten against Garmin burned (`deficit` vs. `surplus`).
- Form submissions (`POST /add`, `POST /delete/{meal_id}`, `POST /login`) return a `303 See Other` redirect back to `/` (the **Post/Redirect/Get** pattern) so refreshing the page in your browser never accidentally resubmits a meal.

### Gemini MCP Server & OAuth 2.0 (PKCE)
- [`app/mcp/server.py`](app/mcp/server.py) exposes a stateless **Streamable HTTP** MCP endpoint at `POST /mcp` with tools for food lookup (`lookup_food`, `save_food_reference`), meals (`log_meal`, `get_today_meals` including Garmin burned/net stats, `delete_meal`), history (`get_health_and_nutrition_history`), and lab results (`log_lab_results`, `get_lab_results`, `delete_lab_result`).
- `lookup_food` and `save_food_reference` use the `food_reference` Supabase table (see [`schema.sql`](schema.sql)) with a source trust hierarchy (`label` > `usda` > `user` > `estimated`) so repeated foods stay consistent. `log_meal` appends a warning note (without blocking the log) if macro calories (`4×P + 4×C + 9×F`) or logged calories diverge from an exact reference entry.
- **Lab test workflow (blood & urine):** Keep original PDFs, docs, or photos (in Portuguese, English, or Italian) in Google Drive. Attach a file in Gemini and ask *"Extract all blood and urine test results in English and save them."* Gemini translates `marker_name` and qualitative values to English, preserves `original_name` and the lab-printed unit/value, and batch-upserts into `public.lab_results` deduplicated by `(test_date, sample_type, marker_name, source_file)`. You can review and filter results at `/labs`.
- When Gemini connects without a token, `/mcp` returns `401 Unauthorized` with a `WWW-Authenticate` header pointing to `/.well-known/oauth-protected-resource` and `/.well-known/oauth-authorization-server`.
- Gemini automatically registers via `POST /oauth/register`, opens `/oauth/authorize` (which asks for your `APP_PIN`), and exchanges the authorization code + PKCE `S256` verifier at `POST /oauth/token`.
- All OAuth codes, access tokens, and refresh tokens are signed with `SECRET_KEY` via `itsdangerous`—requiring no extra database tables and surviving Render restarts.
