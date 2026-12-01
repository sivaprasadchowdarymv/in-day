# 📱 In-Day Android app: setup guide

You end up with a real app on your phone (icon, PIN lock, works offline) plus push alerts.
You don't need Android Studio: GitHub builds the APK for you.

## How it avoids rate limits

```
GitHub Actions (scheduled)        data branch (JSON)               Your phone
──────────────────────────        ──────────────────               ──────────
08:40 brief + watchlist   ──►     news.json  brief.json    ◄──     In-Day app reads JSON only
09:30–15:15 triggers /15m ──►     signals.json                     (never calls Yahoo/NSE)
news refresh 5×/day       ──►     longterm.json                    ntfy app → push alerts
20:30 long-term screen    ──►
```

- **The phone makes zero calls to Yahoo, NSE or news sites.** It only downloads 4 small JSON files from GitHub.
- **Each scheduled run does one batched fetch.** Triggers fetch all 5 watchlist stocks in a single
  request, and the long-term screen fetches gently (3 at a time, cached, merged with the previous good data).
- **If a source fails, nothing breaks.** The pipeline keeps the last good file, and the app shows its cached copy marked "offline".
- **Alerts only go out when something changes**, for example when a pick newly triggers, so there's no spam and no ntfy limits.

---

## Step 1: Make the repo public (required)

The app downloads the JSON from `raw.githubusercontent.com`, which only serves **public** repos without a token.
A public repo also gets **unlimited free GitHub Actions minutes**. A private repo is capped at 2,000 min/month, which this schedule would nearly use up.

1. Before you switch, check that no secrets are in the code. `.streamlit/secrets.toml` and `keystore.p12` are
   in `.gitignore`. Your passwords live in GitHub and Streamlit **Secrets**, which stay private.
2. Go to **GitHub → your `in-day` repo → Settings → General → scroll to "Danger Zone" → Change visibility → Public**.

## Step 2: Push the new code

Unzip and copy everything into your repo folder, **including the hidden `.github` folder**, then:
```bash
cd in-day
git add .
git commit -m "Android app + data pipeline"
git pull --rebase origin main
git push origin main
```
New items: `android/`, `.github/workflows/data-pipeline.yml`, `.github/workflows/build-apk.yml`, `tools/`, `ANDROID_SETUP.md`.
The old `whatsapp-brief.yml` is replaced by `data-pipeline.yml`, which does WhatsApp too. Delete the old one if it's still in your repo: `git rm .github/workflows/whatsapp-brief.yml`.

## Step 3: Allow Actions to write

**Settings → Actions → General → Workflow permissions → "Read and write permissions" → Save.**
The pipeline needs this to publish the `data` branch and the APK release.

## Step 4: Set up push notifications (free)

1. On your phone, install **ntfy** from the Play Store.
2. Choose a hard-to-guess topic name, for example `inday-siva-` followed by random letters (`inday-siva-k7q2xz9m`).
   Anyone who knows the topic name can read it, so keep it random.
3. In ntfy, tap **+**, enter that topic, and leave the server as `ntfy.sh` → **Subscribe**.
4. In GitHub, go to **Settings → Secrets and variables → Actions → New repository secret**:
   - `NTFY_TOPIC` = your topic name

Optional WhatsApp: also add `CALLMEBOT_PHONE` and `CALLMEBOT_APIKEY` (see README).

## Step 5: Run the data pipeline once

1. **Actions → Data pipeline → Run workflow → mode `brief` → Run.** It takes about 2–3 minutes.
2. Run it again with mode **`longterm`**. That takes about 5–8 minutes for Nifty 100.
3. Check: the repo now has a **`data`** branch with `news.json`, `brief.json` and `longterm.json`.
   You should also get an ntfy notification from the brief.

After this it runs on its own, Monday to Friday.

## Step 6 (recommended): Create your signing key

This lets future app updates install over the old one without uninstalling. Do it once, on your laptop:
```bash
pip install cryptography
python tools/make_keystore.py
```
Add the 3 printed values as repo secrets: `ANDROID_KEYSTORE_B64`, `ANDROID_KEYSTORE_PASSWORD`, `ANDROID_KEY_ALIAS`.
**Back up `keystore.p12`** (e.g. Google Drive) and never commit it.
If you skip this step the app still builds and works. You'll just need to uninstall it before each update.

## Step 7: Build the APK

1. **Actions → Build Android APK → Run workflow.** It takes about 4–6 minutes.
2. When it finishes, go to the repo's **Releases** (right side of the repo home page) → **In-Day v1.0.N**.

## Step 8: Install on your phone

1. On your phone, open `github.com/sivaprasadchowdarymv/in-day/releases` in Chrome.
2. Tap **InDay-v1.0.N.apk** to download it.
3. Open the download. Android asks to **allow installs from this source**, so turn it on for Chrome.
4. If **Play Protect** warns "unrecognised app", tap **More details → Install anyway**.
   This happens because it's your own app and not from the Play Store.
5. Open **In-Day**. Read the caution, tick the acknowledgment, and set a **4–6 digit PIN**.

## Daily use

| Time (IST, Mon–Fri) | What happens |
|---|---|
| 07:10 | News refresh |
| **08:40** | **Brief:** top news + 5-stock watchlist → app + ntfy (+ WhatsApp) |
| 09:30–15:15, every 15 min | Live triggers → app, plus an **alert only when a pick triggers or fails** |
| 11:10, 13:10, 17:10, 19:10 | News refresh |
| 20:30 | Long-term screen (Nifty 100) |

Tap ⟳ in the app to fetch the newest data. GitHub's scheduled jobs can start 5–15 minutes late at busy times.

## Updating the app later
Change anything in `android/`, push, and the APK builds automatically. Download the new release and install it over the old one
(if you did Step 6). Changes to the pipeline or the news rules need **no app update**: the app just reads the new data.

## Troubleshooting
| Problem | Fix |
|---|---|
| App says "Couldn't load news… HTTP 404" | The repo isn't public, or the pipeline hasn't run yet (Steps 1 and 5). Check **More → Data source** points to `https://raw.githubusercontent.com/sivaprasadchowdarymv/in-day/data/` |
| "Build Android APK" fails | Open the failed run → copy the red error text → send it to Claude to fix |
| "App not installed" | An older build was signed with a different key. Uninstall In-Day, then install again |
| Pipeline push fails (403) | Step 3: Read and write permissions |
| Scheduled runs stopped | GitHub pauses schedules in repos with no commits to `main` for 60 days. Open **Actions → Data pipeline → Enable workflow** |
| Forgot PIN | Android Settings → Apps → In-Day → Storage → Clear data (then set it up again) |
| No triggers on a holiday | Expected. The schedule doesn't know NSE holidays |

⚠️ Trading is injurious to financial health. More than 70% of individual intraday traders lost money in FY23 (SEBI).
This app is a research aid, not investment advice.
