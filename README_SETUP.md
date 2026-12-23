# NSE EOD Swing Momentum Agent -- Zero-Touch Automation Bundle

Once activated (~10 minutes one-time), this runs **completely automatically** every Monday-Friday at **~6:47 PM IST** in the cloud via GitHub Actions (free tier, no laptop needed) and updates a **mobile-friendly Streamlit web dashboard** automatically.

## What's Inside This Bundle
| File | Purpose |
| :--- | :--- |
| `step1_screener.py` | Nifty 200 EOD screen (`yfinance` + NSE `sec_bhavdata_full` delivery CSV + official NSE MCP breadth/corporate actions) |
| `step2_ai_analyst.py` | Gemini API (`google-genai` Interactions API) structured JSON analyst & scorecard generator (with automatic rule-based fallback if key is unset/rate-limited) |
| `run_daily.py` | Orchestrator: skips weekends, runs STRICT -> auto-RELAXED fallback if 0 hits, logs `A_HIGH` / `B_WATCH` to `output/history_log.csv` |
| `step3_dashboard.py` | Mobile-friendly Streamlit web app with filters, entry/SL/target cards, TradingView buttons, CSV download, and auto-sync from GitHub Raw |
| `.github/workflows/daily_eod_scan.yml` | Cloud scheduler running Mon-Fri at `13:17 UTC` (6:47 PM IST) and saving updated `output/*` back to your repo |
| `extras/optional_google_sheets_sync.gs` | Optional Apps Script to mirror daily JSON picks into a Google Sheet tab |

---

## One-Time Activation (Only 3 Steps -- Never Needed Again)

### Step 1: Get a Free Gemini API Key (~2 mins)
1. Go to **https://aistudio.google.com/** and sign in with Google.
2. Click **Get API key** -> **Create API key** and copy it (`AIza...`).
*(No credit card required on the free tier; defaults to `gemini-3.8-flash` with fallback to `gemini-4-hydrogen` / `gemini-3.5-flash-lite`.)*

### Step 2: Upload to GitHub & Enable Automation (~5 mins)
1. Create a new GitHub repository (e.g. `nse-swing-agent`). **Public** lets Streamlit fetch raw JSON with zero token setup; **Private** also works (Streamlit reads from repo directly).
2. Unzip this package and upload all files & folders **including `.github/workflows/daily_eod_scan.yml` and `.streamlit/config.toml`** to the `main` branch.
   *(Tip: Uploading via `git push` preserves hidden `.github/` and `.streamlit/` folders reliably.)*
   ```bash
   git init
   git add .
   git commit -m "Initial NSE EOD swing agent"
   git branch -M main
   git remote add origin https://github.com/<YOUR_USER>/<YOUR_REPO>.git
   git push -u origin main
   ```
3. On GitHub -> **Settings** -> **Secrets and variables** -> **Actions** -> **New repository secret**:
   - Name: `GEMINI_API_KEY`
   - Value: your API key from Step 1
4. Go to **Actions** tab -> click **Daily NSE EOD Swing Scan** -> **Run workflow** (first manual test!). Confirm `output/latest_report.json` gets committed after ~2-3 minutes.

### Step 3: Deploy Free Mobile Web Dashboard (~3 mins)
1. Go to **https://share.streamlit.io/** -> sign in with GitHub -> **Create app**.
2. Pick your repo, branch `main`, main file path **`step3_dashboard.py`**, and click **Deploy**.
3. *(Recommended for public repos so daily commits appear within 5 min even without app reboot)*: Open App **Settings -> Secrets** and paste:
   ```toml
   REPORT_JSON_URL = "https://raw.githubusercontent.com/<YOUR_USER>/<YOUR_REPO>/main/output/latest_report.json"
   HISTORY_CSV_URL = "https://raw.githubusercontent.com/<YOUR_USER>/<YOUR_REPO>/main/output/history_log.csv"
   ```
4. Bookmark the Streamlit URL on your phone home screen. Done!

---

## Notes & Disclaimers
- NSE Bhavcopy MCP (`https://mcp.nseindia.in/bhavcopy/cm/mcp`) is public/free, unadjusted, and has no delivery data; this pipeline pairs it automatically with adjusted `yfinance` prices and official `sec_bhavdata_full` delivery CSVs.
- GitHub Actions cron runs can occasionally start 5-15 minutes late during busy UTC hours, so fresh reports normally land between **6:47 PM and 7:15 PM IST**.
- This is an automated research & screening aid, not personalized financial advice or a guarantee of 20% returns.
