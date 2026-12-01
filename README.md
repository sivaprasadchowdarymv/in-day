# 📈 Premarket Intraday Agent (NSE)

**📱 Android app:** see [ANDROID_SETUP.md](ANDROID_SETUP.md). It's a PIN-locked APK built by GitHub Actions, gets push alerts, and makes no rate-limited calls from the phone.

**📰 News Radar.** Gathers free news and exchange filings, links each story to NSE stocks,
scores its likely price impact, and summarises the top 20 market-moving stories.

Upload the morning premarket-report screenshots (Stocks in News, F&O ban, GIFT Nifty,
FII/DII, ADRs). The app reads them with OCR, scores every stock on news sentiment ×
deal materiality × liquidity × market tone, and ranks a top-N intraday watchlist with
trade plans. After 09:30 IST it checks live opening-range and VWAP triggers.

> ⚠️ **Caution: trading is injurious to financial and mental health.** As per SEBI, more than 70%
> of individual intraday traders made losses in FY23, and about 9 in 10 individual F&O traders lose
> money. This is a research aid only. It does not place orders and is not investment advice.

## 🔐 Login setup (required, since the app stays locked until users are added)
1. Generate a password hash on your machine:
   ```bash
   python streamlit_app.py --hash-password
   ```
2. Copy `.streamlit/secrets.toml.example` to `.streamlit/secrets.toml` (for local runs) and paste
   the hash in. On **Streamlit Cloud**, paste the same TOML into *App → Settings → Secrets*.
3. Add more users with more `[auth.users.<name>]` blocks.

Security details:
- Passwords are stored only as salted PBKDF2-SHA256 hashes (260k iterations) and compared in constant time.
- After 5 failed attempts the login locks for 5 minutes. Sessions expire after 12 hours.
- Users must tick the caution acknowledgment before they can sign in.
- `secrets.toml` is gitignored, so it is never pushed. For quick local testing only:
  `PREMARKET_AUTH_DISABLED=1 streamlit run streamlit_app.py`.
- Refreshing the browser tab starts a new session, so you'll need to sign in again.

## Deploy on Streamlit Community Cloud
1. Push this folder to a GitHub repo (public, or private with Streamlit access granted).
2. Go to <https://share.streamlit.io> → **Create app** → pick the repo and branch.
3. Main file: `streamlit_app.py`. Python version: 3.11 or 3.12 (Advanced settings).
4. Before or after deploying, add your `[auth]` users under **Settings → Secrets**.
5. Deploy. `packages.txt` installs Tesseract OCR and `requirements.txt` installs the Python deps.

No API keys or secrets are needed. Market data comes from yfinance (free, intraday about 15 min
delayed) and the NSE equity master list.

## Run locally
```bash
pip install -r requirements.txt
sudo apt install tesseract-ocr          # Windows: UB-Mannheim installer (auto-detected)
streamlit run streamlit_app.py
# or headless:
python streamlit_app.py shot1.jpg shot2.jpg          # screenshots only
python streamlit_app.py --news                       # top-20 news + watchlist from free sources
python streamlit_app.py --news shot1.jpg shot2.jpg   # both
```

## 📲 WhatsApp automation
Every weekday the free **GitHub Actions** `Data pipeline` workflow runs the agent and sends you:
- **08:45 IST: premarket brief**, with market tone, macro themes, the top 10 news stories (sentiment and
  linked stocks), the top-5 intraday watchlist with plans, and the caution.
- **about 09:45 IST: live triggers**, showing for each pick whether it is LONG/SHORT TRIGGERED, BIAS FAILED, or still waiting. Phone alerts via ntfy go out whenever a pick changes state.

### Setup (about 5 minutes)
1. **Get a free CallMeBot key (personal use).** Save **+34 644 51 95 23** as a contact. On WhatsApp, send it
   `I allow callmebot to send me messages`, then wait for the reply that contains your **APIKEY**.
   (If nothing arrives within 2 minutes, try again after 24 hours. Check callmebot.com for the current number.)
2. **Add the GitHub secrets.** In the repo, go to **Settings → Secrets and variables → Actions → New repository secret**:
   - `CALLMEBOT_PHONE` = `+91XXXXXXXXXX` (your WhatsApp number, with country code)
   - `CALLMEBOT_APIKEY` = the key from step 1
3. **Test it.** Go to **Actions → Data pipeline → Run workflow** (mode `brief`).
   The brief should reach your WhatsApp within about 2 minutes.
4. After that it runs automatically Mon–Fri. GitHub's scheduled jobs can start 5–15 minutes late at busy times.

Optional:
- **More people:** each person activates CallMeBot themselves. Then set
  `CALLMEBOT_RECIPIENTS` = `+91AAA:KEY1,+91BBB:KEY2`.
- **Official route (business or groups):** set `WA_PROVIDER=meta` with `META_WA_TOKEN`, `META_WA_PHONE_ID` and
  `META_WA_TO`. Meta charges per message, and messages your business sends first must use an approved template.
- **Buttons in the app:** add the `[whatsapp]` block from `secrets.toml.example` to the Streamlit secrets.
  This enables the 📲 *Send to WhatsApp* buttons on the News and Watchlist tabs.
- **Holidays:** the schedule doesn't know NSE holidays. On those days you'll get a brief with older news.

CLI: `python streamlit_app.py --whatsapp` (brief) · `python streamlit_app.py --signals --whatsapp` (triggers).

## 💎 Long-term screener
Pick a universe (Nifty 50 / Next 50 / 100 / 200 / Midcap 150, loaded live from NSE with a built-in
fallback list, or your own symbols). For each stock it pulls free yfinance fundamentals and 3 years
of prices, then scores 0–100 as percentiles within that universe:

| Factor | Default weight | Inputs |
|---|---|---|
| Quality | 30 | ROE, operating margin, debt/equity (debt ignored for banks and NBFCs) |
| Growth | 25 | 3–4 yr profit and revenue CAGR, latest YoY EPS and revenue growth |
| Value | 20 | PE vs sector median, PEG |
| Momentum | 10 | % above 200-day average, 1-yr return |
| Analyst upside | 15 | mean target vs price (only when 3 or more analysts cover it) |

Buckets: 🛡 **Core compounder** (high quality, large cap, low volatility), 🚀 **High-upside**
(strong growth or ≥25% analyst upside), 👀 **Watch**, ⚠ **Avoid / research more** (2+ red flags:
low ROE, high debt, PE > 80, losses, falling earnings, downtrend, volatility > 45%). Each stock gets a
one-line summary. Weights are adjustable, and results can be filtered by sector and exported to CSV.
Fundamentals are cached for 24 h. A first run on Nifty 100 takes about 1–2 minutes.

CLI: `python streamlit_app.py --longterm` (Nifty 100) or `python streamlit_app.py --longterm BEL DIXON SBIN`.

## News Radar: free sources
| Source | What it adds |
|---|---|
| ET Markets / Stocks / Economy RSS | Market, stock and macro news |
| Moneycontrol Markets / Business / Results RSS | Corporate news, quarterly results |
| Mint Markets / Companies RSS | Market and company news |
| Business Standard Markets / Companies RSS | Market and company news |
| BusinessLine Markets RSS | Market news |
| RBI press releases RSS | Policy, rates, regulation |
| Google News RSS (3 queries) | Broad coverage, global cues, and per-stock headlines for each pick |
| NSE corporate announcements API | Filings (orders, M&A, results, pledges). Routine filings are filtered out |
| BSE corporate announcements API | Same, for BSE |

**How a story is ranked:** impact = |rule-based sentiment| × source credibility × stock or
macro relevance × recency decay (about 14 h) × corroboration (the same story across outlets is
merged and counted) × a watchlist boost. Each of the top stories gets a short summary, a
"why it matters" line (direction, affected stocks or sectors, reasons) and a source link.
Stock-linked stories also feed the watchlist ranking. Turn this off with the sidebar toggle.

On Streamlit Cloud, NSE and occasionally other sites may block shared IPs. The **Source status**
panel shows which sources worked, and the radar still works with whatever loads.

## Files
| File | Purpose |
|---|---|
| `streamlit_app.py` | The whole app: OCR → parse → score → rank → live triggers |
| `requirements.txt` | Python dependencies |
| `packages.txt` | apt packages for Streamlit Cloud (Tesseract) |
| `.streamlit/config.toml` | Theme and upload limit |
| `.github/workflows/data-pipeline.yml` | Scheduled data → JSON on the `data` branch, plus ntfy and WhatsApp alerts |
| `.github/workflows/build-apk.yml` | Builds the Android APK and publishes a Release |
| `android/` | Android app (Java WebView shell + offline HTML UI) |
| `tools/make_keystore.py` | One-time APK signing key |
| `.streamlit/secrets.toml.example` | Login config template (copy it, never commit the real one) |

## Notes
- **GIFT Nifty sign:** the report shows up/down by colour, which OCR loses. The app works out
  the sign from Nifty's previous close. Override it in the sidebar if needed.
- **Symbols:** fix any wrong match in the editable table. Add recurring ones to `ALIASES`.
- **Rate limits:** Streamlit Cloud shares IPs, so Yahoo may throttle. Responses are cached
  (daily data 3 h, intraday 2 min) and requests are retried. If data is missing, rerun after a minute.
- **NSE list:** nseindia.com sometimes blocks cloud IPs. The app then falls back to the
  built-in alias table and you can edit symbols in the UI.
- **Tuning:** stock rules are `RULES` and macro or sector rules are `MACRO_RULES` (regex, weight,
  tag), and sources are listed in `FEEDS`. Add or remove RSS URLs freely.
