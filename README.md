# V3 Strategy WebApp (multi-user, paper-first)

Webpage + installable Android app (PWA) for the V3 strategy:
NIFTY + SENSEX · 2 lots · score ≥5/8 · entries 10:00–12:00 & 13:15–14:55 ·
overall daily loss cap −₹4,000 · profit lock +₹8,000, max 5 trades/day, max 2 concurrent.

- **Paper mode (default):** every registered user gets simulated trades (Black–Scholes modeled premiums). No broker login needed.
- **Live mode (per user, OFF by default):** a user can save their own HDFC Sky credentials
  (encrypted with Fernet `MASTER_KEY`) and enable live trading. The server will only execute
  live orders when **both** the user enables it **and** the server env `ALLOW_LIVE_TRADING=true`.
  Keep it `false` until paper testing + compliance review are complete.

## Run locally

```bash
pip install -r requirements.txt
# optional but recommended: set MASTER_KEY and JWT_SECRET (see .env.example)
uvicorn app:app --host 0.0.0.0 --port 8000
```
Open http://localhost:8000 — register, then use **Run one cycle now** / **Demo run**,
or enable the strategy and set `RUN_LIVE_LOOP=true` before starting the server
(background loop runs enabled users' cycles every 60s during market hours).

Data: `v3_webapp.db` (SQLite, created automatically) and `.master_key` (auto-generated locally if `MASTER_KEY` is unset — back it up; losing it loses stored credentials).

## Deploy so it runs anywhere (HTTPS required for APK/PWA install)

Any of these work with the included `Dockerfile` (or just `pip install -r requirements.txt` + `uvicorn app:app`):

- **Render / Railway / Fly.io** (easiest): create a web service from this folder, set env vars from `.env.example`, deploy. Use a persistent disk/volume for `v3_webapp.db` + `.master_key` (or set `MASTER_KEY` env and accept DB reset risk).
- **VPS (DigitalOcean/Hetzner/etc.):** `docker build -t v3web . && docker run -d --restart unless-stopped -p 8000:8000 --env-file .env -v v3data:/app/data...` — adjust paths, put Nginx/Caddy in front for HTTPS.

Set in hosting env (never in code):
- `MASTER_KEY` (Fernet key), `JWT_SECRET` (long random)
- `ALLOW_LIVE_TRADING=false` initially, `RUN_LIVE_LOOP=true` for always-on paper cycles

## Make the APK (direct file to share)

The APK is a wrapper around the hosted webpage (Trusted Web Activity). No Android SDK needed:

1. Deploy the site on **HTTPS** (above) and verify the URL loads on your phone.
2. Go to **https://www.pwabuilder.com**, enter your HTTPS URL.
3. Choose **Android package** → generates an **APK** (and AAB for Play Store later).
4. Download the APK and share/send that file. Users install it after enabling
   "Install via unknown apps" for their browser/files app.
5. Updates: redeploy the website — the APK wrapper loads the live site, no reinstall needed
   (bump the service-worker cache version in `static/sw.js` when you change the frontend).

Google Play Store later: upload the AAB from PWABuilder; expect a financial-services
declaration and review. Start with the direct APK.

## Security checklist (do these before giving it to anyone)

1. **Rotate secrets in the old local bot files.** `hdfc_sky_bot.py` contains a hardcoded
   HDFC API key, client ID and Telegram bot token. If that file was ever shared/sent anywhere,
   treat those as compromised: generate a new HDFC API key and a new Telegram bot token.
2. **Never** put any user's broker credentials, your `MASTER_KEY`, or `JWT_SECRET` into the
   APK/website code. The APK contains only the website URL.
3. Each user must use **their own** broker account/API key. Broker access tokens typically
   expire daily — users must paste a fresh token each morning (the dashboard shows
   "not connected" until they do). Paper mode needs no token.
4. Back up `MASTER_KEY` separately from the server DB. Losing it = all saved credentials unrecoverable (users just reconnect).
5. Use HTTPS everywhere; don't expose the dev server (`uvicorn` plain HTTP) publicly.

## Compliance warning (not legal advice)

Auto-trading other people's demat accounts as a service, and distributing algo/strategy
products in India, can fall under SEBI investment-adviser / research-analyst regulations
and the exchange/broker algo-API framework (algo registration, API limits, audit trails).
Consult a compliance professional before enabling live mode for the public.
The safe launch sequence is: **paper-only beta → signal dashboard → live per-user only after review.**

## API summary

- `POST /api/auth/register` / `POST /api/auth/login` → JWT
- `GET /api/status`, `GET /api/me`, `GET /api/trades` (auth)
- `PUT /api/settings` {strategy_enabled} · `POST /api/settings/live` {enabled, confirm}
- `POST/DELETE /api/broker/credentials` (encrypted vault; GET never returns secrets)
- `POST /api/strategy/run-once?demo=false|true` — one strategy cycle for the logged-in user
- `GET /api/health`

## Known MVP limitations

- Live HDFC execution uses symbol-based orders (no scrip-master token resolution server-side yet)
  and modeled-premium entries; exit management in live mode is modeled, not tick-based option LTP.
  Test live mode with tiny size in your own account first, during market hours, with someone watching.
- Paper premiums are Black–Scholes modeled (like `backtest_realpremium_*.py`), not real option quotes.
- SQLite is fine for a small beta; move to Postgres before many users.
- One global signal computation per cycle; per-user variety comes from guards/entry timing, not different signals.
