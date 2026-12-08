"""
V3 multi-user web app: signal dashboard + per-user paper auto-trading,
with optional per-user live trading (DISABLED unless env ALLOW_LIVE_TRADING=true
AND the user explicitly enables live mode in the dashboard).

Run locally:  uvicorn app:app --host 0.0.0.0 --port 8000
See README.md for deployment + APK instructions.
"""
import base64
import datetime
import hashlib
import hmac
import json
import math
import os
import sqlite3
import threading
import time

import jwt
import pandas as pd
import requests
from cryptography.fernet import Fernet
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
# On cloud hosts, point DATA_DIR at a persistent disk so the DB + master key survive redeploys.
DATA_DIR = os.environ.get("DATA_DIR", BASE_DIR)
os.makedirs(DATA_DIR, exist_ok=True)
DB_PATH = os.path.join(DATA_DIR, "v3_webapp.db")
STATIC_DIR = os.path.join(BASE_DIR, "static")

JWT_SECRET = os.environ.get("JWT_SECRET", "dev-change-me-set-in-production")
ALLOW_LIVE_TRADING = os.environ.get("ALLOW_LIVE_TRADING", "false").lower() == "true"
RUN_LIVE_LOOP = os.environ.get("RUN_LIVE_LOOP", "false").lower() == "true"
HDFC_API_BASE = "https://developer.hdfcsky.com/oapi/v1"

# ---------- strategy config (V3-best, overall caps) ----------
NUM_LOTS = 2
MAX_TRADES_PER_DAY = 5
MAX_CONCURRENT_TRADES = 2
MAX_DAILY_LOSS_INR = 4000.0      # OVERALL cap (total, not per lot)
DAILY_PROFIT_LOCK_INR = 8000.0
MIN_SCORE = 5
RISK_FREE_RATE = 0.065
SLIPPAGE_PTS = 0.75
BROKERAGE_PER_ORDER = 20.0
OTHER_CHARGES_PER_TRADE = 5.0
STT_SELL_RATE = 0.001
DEFAULT_VIX = 14.0

INDEX_CONFIG = {
    "NIFTY": {"yahoo_sym": "%5ENSEI", "lot_size": 75, "strike_step": 50, "exchange": "NFO",
              "init_sl": 25.0, "init_target": 55.0, "trail_step": 12.0, "step_buffer": 1.0, "expiry_weekday": 1},
    "SENSEX": {"yahoo_sym": "%5EBSESN", "lot_size": 20, "strike_step": 100, "exchange": "BFO",
               "init_sl": 40.0, "init_target": 90.0, "trail_step": 20.0, "step_buffer": 2.0, "expiry_weekday": 3},
}
BROWSER_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36")

# ---------- vault key ----------
def _load_master_key() -> bytes:
    env_key = os.environ.get("MASTER_KEY")
    if env_key:
        return env_key.encode()
    key_file = os.path.join(DATA_DIR, ".master_key")
    if os.path.exists(key_file):
        with open(key_file, "rb") as f:
            return f.read().strip()
    key = Fernet.generate_key()
    with open(key_file, "wb") as f:
        f.write(key)
    print("[WARN] Generated local MASTER_KEY file (.master_key). In production set MASTER_KEY env var and back it up securely - losing it makes stored broker credentials undecryptable.")
    return key

FERNET = Fernet(_load_master_key())

def vault_encrypt(obj: dict) -> str:
    return FERNET.encrypt(json.dumps(obj).encode()).decode()

def vault_decrypt(text: str) -> dict:
    return json.loads(FERNET.decrypt(text.encode()).decode())

# ---------- database ----------
def db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn

def init_db():
    with db() as c:
        c.execute("""CREATE TABLE IF NOT EXISTS users(
            id INTEGER PRIMARY KEY AUTOINCREMENT, email TEXT UNIQUE NOT NULL,
            password_hash TEXT NOT NULL, strategy_enabled INT DEFAULT 0,
            live_enabled INT DEFAULT 0, broker_vault TEXT, created_at TEXT)""")
        c.execute("""CREATE TABLE IF NOT EXISTS trades(
            id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INT NOT NULL,
            idx TEXT, side TEXT, mode TEXT, qty INT, strike REAL, entry_premium REAL,
            spot_entry REAL, score INT, entry_time TEXT, exit_time TEXT,
            exit_premium REAL, pnl REAL, status TEXT DEFAULT 'OPEN', note TEXT)""")

def hash_password(password: str) -> str:
    salt = os.urandom(16)
    h = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, 200_000)
    return salt.hex() + "$" + h.hex()

def check_password(password: str, stored: str) -> bool:
    try:
        salt_hex, hash_hex = stored.split("$", 1)
        h = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt_hex), 200_000)
        return hmac.compare_digest(h.hex(), hash_hex)
    except Exception:
        return False

def make_token(user_id: int, email: str) -> str:
    exp = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(days=7)
    return jwt.encode({"sub": str(user_id), "email": email, "exp": exp}, JWT_SECRET, algorithm="HS256")

def current_user(request: Request):
    auth = request.headers.get("Authorization", "")
    if not auth.startswith("Bearer "):
        raise HTTPException(401, "Login required")
    try:
        payload = jwt.decode(auth[7:], JWT_SECRET, algorithms=["HS256"])
    except Exception:
        raise HTTPException(401, "Invalid or expired token")
    with db() as c:
        user = c.execute("SELECT * FROM users WHERE id=?", (int(payload["sub"]),)).fetchone()
    if not user:
        raise HTTPException(401, "User not found")
    return dict(user)

# ---------- market data + indicators (aligned to backtest) ----------
def fetch_5m(yahoo_sym: str, range_param="5d") -> pd.DataFrame:
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{yahoo_sym}?interval=5m&range={range_param}"
    r = requests.get(url, headers={"User-Agent": BROWSER_UA}, timeout=20)
    r.raise_for_status()
    res = r.json()["chart"]["result"][0]
    ts = pd.to_datetime(res["timestamp"], unit="s", utc=True).tz_convert("Asia/Kolkata")
    q = res["indicators"]["quote"][0]
    return pd.DataFrame({"open": q["open"], "high": q["high"], "low": q["low"], "close": q["close"]}, index=ts).dropna()

def compute_all_indicators(candles: pd.DataFrame) -> pd.DataFrame:
    candles = candles.copy()
    candles["ema9"] = candles["close"].ewm(span=9, adjust=False).mean()
    candles["ema21"] = candles["close"].ewm(span=21, adjust=False).mean()
    candles["ema200"] = candles["close"].ewm(span=200, adjust=False).mean()
    weight = (candles["high"] - candles["low"]).replace(0, 0.05)
    candles["vwap"] = (candles["close"] * weight).cumsum() / weight.cumsum()
    delta = candles["close"].diff()
    gain = delta.clip(lower=0).ewm(alpha=1/14, adjust=False).mean()
    loss = (-delta.clip(upper=0)).ewm(alpha=1/14, adjust=False).mean().replace(0, 1e-9)
    candles["rsi"] = 100 - (100 / (1 + gain / loss))
    tr = pd.concat([candles["high"]-candles["low"],
                    (candles["high"]-candles["close"].shift(1)).abs(),
                    (candles["low"]-candles["close"].shift(1)).abs()], axis=1).max(axis=1)
    candles["atr"] = tr.ewm(alpha=1/14, adjust=False).mean()
    up = candles["high"].diff(); dn = -candles["low"].diff()
    pdm = up.where((up > dn) & (up > 0), 0.0); mdm = dn.where((dn > up) & (dn > 0), 0.0)
    atr_safe = candles["atr"].replace(0, 1e-9)
    pdi = 100 * (pdm.ewm(alpha=1/14, adjust=False).mean() / atr_safe)
    mdi = 100 * (mdm.ewm(alpha=1/14, adjust=False).mean() / atr_safe)
    dx = 100 * (pdi-mdi).abs() / (pdi+mdi).replace(0, 1e-9)
    candles["adx"] = dx.ewm(alpha=1/14, adjust=False).mean()
    candles["swing_high"] = candles["high"].shift(1).rolling(10).max()
    candles["swing_low"] = candles["low"].shift(1).rolling(10).min()
    dev_high = candles["high"].expanding().max(); dev_low = candles["low"].expanding().min()
    dev_range = dev_high - dev_low
    pivot = (dev_high + dev_low + candles["close"]) / 3.0
    candles["pivot"] = pivot; candles["r2_std"] = pivot + dev_range; candles["s2_std"] = pivot - dev_range
    return candles

def detect_smc(df):
    if len(df) < 6:
        return "NEUTRAL"
    c1, c2, c3 = df.iloc[-4], df.iloc[-3], df.iloc[-2]
    body = abs(c2["close"] - c2["open"])
    avg_range = (df["high"] - df["low"]).tail(10).mean()
    if c2["close"] > c2["open"] and body >= 0.8 * avg_range and c3["low"] >= c1["high"] * 0.9995:
        return "BULLISH_SMC"
    if c2["close"] < c2["open"] and body >= 0.8 * avg_range and c3["high"] <= c1["low"] * 1.0005:
        return "BEARISH_SMC"
    return "NEUTRAL"

def evaluate_v3(df_day: pd.DataFrame):
    """df_day = today's 5m bars with indicators. Returns CE/PE signal on last bar or None."""
    if df_day is None or len(df_day) < 12:
        return None
    curr, prev = df_day.iloc[-1], df_day.iloc[-2]
    if pd.isna(curr.get("r2_std")) or curr["close"] >= curr["r2_std"] or curr["close"] <= curr["s2_std"]:
        return None
    smc = detect_smc(df_day)
    bull_cross = prev["ema9"] <= prev["ema21"] and curr["ema9"] > curr["ema21"]
    bear_cross = prev["ema9"] >= prev["ema21"] and curr["ema9"] < curr["ema21"]
    bull_bos = pd.notna(curr["swing_high"]) and curr["close"] > curr["swing_high"]
    bear_bos = pd.notna(curr["swing_low"]) and curr["close"] < curr["swing_low"]
    if curr["close"] > curr["open"] and curr["ema9"] > curr["ema21"] and curr["close"] > curr["vwap"] and 55.0 <= curr["rsi"] <= 78.0 and curr["adx"] >= 18.0:
        tags = ["EMA+VWAP", "RSI", "ADX"]
        if bull_cross: tags.append("EMA_CROSS")
        if smc == "BULLISH_SMC": tags.append("SMC")
        if bull_bos: tags.append("BOS")
        if curr["close"] > curr["ema200"]: tags.append("200EMA")
        if curr["close"] >= curr["pivot"]: tags.append("PIVOT")
        if len(tags) >= MIN_SCORE:
            return {"side": "CE", "score": len(tags)}
    if curr["close"] < curr["open"] and curr["ema9"] < curr["ema21"] and curr["close"] < curr["vwap"] and 22.0 <= curr["rsi"] <= 45.0 and curr["adx"] >= 18.0:
        tags = ["EMA+VWAP", "RSI", "ADX"]
        if bear_cross: tags.append("EMA_CROSS")
        if smc == "BEARISH_SMC": tags.append("SMC")
        if bear_bos: tags.append("BOS")
        if curr["close"] < curr["ema200"]: tags.append("200EMA")
        if curr["close"] <= curr["pivot"]: tags.append("PIVOT")
        if len(tags) >= MIN_SCORE:
            return {"side": "PE", "score": len(tags)}
    return None

def in_prime_window(t: datetime.time) -> bool:
    return (datetime.time(10, 0) <= t <= datetime.time(12, 0)) or (datetime.time(13, 15) <= t <= datetime.time(14, 55))

# ---------- Black-Scholes (paper premium model) ----------
def _norm_cdf(x):
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))

def bs_price(spot, strike, t_years, sigma, is_call):
    t_years = max(t_years, 1e-6); sigma = min(max(sigma, 0.03), 0.60)
    d1 = (math.log(spot/strike) + (RISK_FREE_RATE + 0.5*sigma*sigma)*t_years) / (sigma*math.sqrt(t_years))
    d2 = d1 - sigma*math.sqrt(t_years)
    disc_k = strike * math.exp(-RISK_FREE_RATE*t_years)
    if is_call:
        return max(0.05, spot*_norm_cdf(d1) - disc_k*_norm_cdf(d2))
    return max(0.05, disc_k*_norm_cdf(-d2) - spot*_norm_cdf(-d1))

def next_expiry_date(entry_date, expiry_weekday):
    delta = (expiry_weekday - entry_date.weekday()) % 7
    return entry_date + datetime.timedelta(days=delta)

def modeled_entry_premium(cfg, side, spot, ts, vix_series):
    step = cfg["strike_step"]
    strike = float(round(spot/step)*step)
    vix = DEFAULT_VIX
    if vix_series is not None and len(vix_series):
        pos = vix_series.index.searchsorted(ts, side="right") - 1
        if pos >= 0:
            vix = float(vix_series.iloc[pos])
    sigma = min(max(vix/100.0, 0.07), 0.40)
    expiry = next_expiry_date(ts.date(), cfg["expiry_weekday"])
    close_dt = datetime.datetime.combine(ts.date(), datetime.time(15, 30), tzinfo=getattr(ts, "tzinfo", None))
    frac = max((close_dt - ts).total_seconds(), 0.0) / 86400.0
    t_days = max((expiry - ts.date()).days + frac, 0.05)
    prem = bs_price(spot, strike, t_days/365.0, sigma, side == "CE")
    return strike, prem + SLIPPAGE_PTS

# ---------- live broker execution (DISABLED unless ALLOW_LIVE_TRADING=true) ----------
def hdfc_place_order(creds: dict, exchange: str, symbol: str, side: str, qty: int, price: float):
    """Place a LIMIT order with a user's own HDFC Sky credentials. Only called in LIVE mode."""
    url = f"{HDFC_API_BASE}/orders?api_key={creds['api_key']}"
    payload = {
        "client_id": creds["client_id"], "device": "WEB", "disclosed_quantity": 0,
        "execution_type": "REGULAR", "exchange": exchange,
        "instrument_token": symbol, "is_trailing": False,
        "order_side": side, "order_type": "LIMIT", "price": float(price),
        "product": "MIS", "quantity": int(qty), "trailing_stop_loss": "0.00",
        "trigger_price": 0.0, "validity": "DAY",
    }
    headers = {"Authorization": creds["access_token"], "Content-Type": "application/json",
               "User-Agent": "Mozilla/5.0"}
    resp = requests.post(url, headers=headers, json=payload, timeout=10)
    if resp.status_code != 200:
        raise RuntimeError(f"HDFC order HTTP {resp.status_code}: {resp.text[:200]}")
    data = resp.json()
    if str(data.get("status", "")).lower() == "success" or data.get("meta", {}).get("statusCode") == "OK":
        d = data.get("data", {})
        return d.get("oms_order_id") or d.get("order_id") or d.get("orderId")
    raise RuntimeError(f"HDFC order rejected: {resp.text[:200]}")

# ---------- strategy cycle ----------
def fetch_bundle():
    bundle = {}
    for idx, cfg in INDEX_CONFIG.items():
        try:
            raw = fetch_5m(cfg["yahoo_sym"], "5d")
            last_date = raw.index[-1].date()
            day_df = raw[raw.index.date == last_date]
            bundle[idx] = compute_all_indicators(day_df) if len(day_df) >= 12 else None
        except Exception:
            bundle[idx] = None
    try:
        vix = fetch_5m("%5EINDIAVIX", "5d")["close"].dropna().sort_index()
    except Exception:
        vix = pd.Series(dtype=float)
    return bundle, vix

def today_trades(user_id: int):
    ist_today = datetime.datetime.now().date().isoformat()
    with db() as c:
        rows = c.execute("SELECT * FROM trades WHERE user_id=? AND substr(entry_time,1,10)=?", (user_id, ist_today)).fetchall()
    return [dict(r) for r in rows]

def run_cycle(user: dict, force_demo=False):
    """One strategy pass for a user. Returns list of action dicts. Paper by default."""
    now = datetime.datetime.now()
    actions = []
    todays = today_trades(user["id"])
    trades_taken = len(todays)
    open_trades = [t for t in todays if t["status"] == "OPEN"]
    daily_pnl = sum((t["pnl"] or 0) for t in todays if t["status"] == "CLOSED")

    if trades_taken >= MAX_TRADES_PER_DAY:
        return [{"action": "blocked", "reason": "max trades/day reached"}]
    if daily_pnl <= -MAX_DAILY_LOSS_INR:
        return [{"action": "blocked", "reason": "daily loss guard (-4000 overall) hit"}]
    if daily_pnl >= DAILY_PROFIT_LOCK_INR:
        return [{"action": "blocked", "reason": "daily profit lock (+8000) hit"}]
    if not force_demo and not in_prime_window(now.time()):
        return [{"action": "no_signal", "reason": "outside entry windows (10:00-12:00, 13:15-14:55 IST)"}]

    bundle, vix_series = fetch_bundle()
    live_mode = bool(user.get("live_enabled")) and ALLOW_LIVE_TRADING and bool(user.get("broker_vault"))
    for idx_name, cfg in INDEX_CONFIG.items():
        if len(open_trades) >= MAX_CONCURRENT_TRADES:
            actions.append({"action": "blocked", "index": idx_name, "reason": "max concurrent reached"})
            break
        if any(t["idx"] == idx_name for t in open_trades):
            continue
        df_day = bundle.get(idx_name)
        sig = evaluate_v3(df_day) if df_day is not None else None
        if not sig:
            actions.append({"action": "no_signal", "index": idx_name})
            continue
        curr = df_day.iloc[-1]
        spot = float(curr["close"]); ts = df_day.index[-1]
        strike, entry_premium = modeled_entry_premium(cfg, sig["side"], spot, ts, vix_series)
        qty = cfg["lot_size"] * NUM_LOTS
        note = "demo" if force_demo else ""
        if live_mode:
            # LIVE branch: disabled unless server env + user toggle + vault credentials all present.
            creds = vault_decrypt(user["broker_vault"])
            symbol = f"{idx_name}{int(strike)}{sig['side']}"
            try:
                order_id = hdfc_place_order(creds, cfg["exchange"], symbol, "BUY", qty, round(entry_premium * 1.03, 2))
            except Exception as e:
                actions.append({"action": "live_failed", "index": idx_name, "error": str(e)})
                continue
            with db() as c:
                c.execute("INSERT INTO trades(user_id,idx,side,mode,qty,strike,entry_premium,spot_entry,score,entry_time,note) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                          (user["id"], idx_name, sig["side"], "LIVE", qty, strike, entry_premium, spot, sig["score"], now.isoformat(), f"order={order_id} {note}"))
            actions.append({"action": "live_entry", "index": idx_name, "side": sig["side"], "order_id": order_id})
        else:
            with db() as c:
                c.execute("INSERT INTO trades(user_id,idx,side,mode,qty,strike,entry_premium,spot_entry,score,entry_time,note) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                          (user["id"], idx_name, sig["side"], "PAPER", qty, strike, entry_premium, spot, sig["score"], now.isoformat(), note))
            trades_taken += 1
            actions.append({"action": "paper_entry", "index": idx_name, "side": sig["side"], "score": sig["score"],
                            "entry_premium": round(entry_premium, 2), "qty": qty})
    return actions

def background_loop():
    while True:
        try:
            now = datetime.datetime.now()
            if datetime.time(9, 15) <= now.time() <= datetime.time(15, 30):
                with db() as c:
                    users = [dict(r) for r in c.execute("SELECT * FROM users WHERE strategy_enabled=1").fetchall()]
                for u in users:
                    try:
                        run_cycle(u)
                    except Exception as e:
                        print(f"[loop] user {u['id']} error: {e}")
        except Exception as e:
            print(f"[loop] error: {e}")
        time.sleep(60)

# ---------- API ----------
app = FastAPI(title="V3 Strategy WebApp (paper-first)")
# Allow the APK WebView (file:// origin) and any hosted frontend to call the API.
# Auth uses Bearer tokens (no cookies), so allow_credentials stays False.
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
    allow_credentials=False,
)
init_db()
if RUN_LIVE_LOOP:
    threading.Thread(target=background_loop, daemon=True).start()

class AuthIn(BaseModel):
    email: str
    password: str

class BrokerIn(BaseModel):
    api_key: str
    client_id: str
    access_token: str

class SettingsIn(BaseModel):
    strategy_enabled: bool

class LiveIn(BaseModel):
    enabled: bool
    confirm: bool = False

@app.post("/api/auth/register")
def register(body: AuthIn):
    if len(body.password) < 8:
        raise HTTPException(400, "Password must be at least 8 characters")
    with db() as c:
        if c.execute("SELECT id FROM users WHERE email=?", (body.email,)).fetchone():
            raise HTTPException(400, "Email already registered")
        cur = c.execute("INSERT INTO users(email,password_hash,created_at) VALUES(?,?,?)",
                        (body.email, hash_password(body.password), datetime.datetime.now().isoformat()))
        uid = cur.lastrowid
    return {"token": make_token(uid, body.email), "email": body.email}

@app.post("/api/auth/login")
def login(body: AuthIn):
    with db() as c:
        user = c.execute("SELECT * FROM users WHERE email=?", (body.email,)).fetchone()
    if not user or not check_password(body.password, user["password_hash"]):
        raise HTTPException(401, "Invalid email or password")
    return {"token": make_token(user["id"], user["email"]), "email": user["email"]}

@app.get("/api/me")
def me(user: dict = Depends(current_user)):
    return {
        "email": user["email"], "strategy_enabled": bool(user["strategy_enabled"]),
        "live_enabled": bool(user["live_enabled"]),
        "live_allowed_by_server": ALLOW_LIVE_TRADING,
        "has_broker_credentials": bool(user["broker_vault"]),
    }

@app.put("/api/settings")
def set_settings(body: SettingsIn, user: dict = Depends(current_user)):
    with db() as c:
        c.execute("UPDATE users SET strategy_enabled=? WHERE id=?", (1 if body.strategy_enabled else 0, user["id"]))
    return {"strategy_enabled": body.strategy_enabled}

@app.post("/api/settings/live")
def set_live(body: LiveIn, user: dict = Depends(current_user)):
    if body.enabled:
        if not body.confirm:
            raise HTTPException(400, "Confirm live trading by sending confirm=true")
        if not ALLOW_LIVE_TRADING:
            raise HTTPException(403, "Server has live trading DISABLED (ALLOW_LIVE_TRADING=false). Paper mode only.")
        if not user["broker_vault"]:
            raise HTTPException(400, "Connect broker credentials first")
    with db() as c:
        c.execute("UPDATE users SET live_enabled=? WHERE id=?", (1 if body.enabled else 0, user["id"]))
    return {"live_enabled": body.enabled}

@app.post("/api/broker/credentials")
def save_broker(body: BrokerIn, user: dict = Depends(current_user)):
    enc = vault_encrypt({"api_key": body.api_key.strip(), "client_id": body.client_id.strip(), "access_token": body.access_token.strip()})
    with db() as c:
        c.execute("UPDATE users SET broker_vault=? WHERE id=?", (enc, user["id"]))
    return {"saved": True, "api_key_last4": body.api_key.strip()[-4:]}

@app.delete("/api/broker/credentials")
def delete_broker(user: dict = Depends(current_user)):
    with db() as c:
        c.execute("UPDATE users SET broker_vault=NULL, live_enabled=0 WHERE id=?", (user["id"],))
    return {"deleted": True}

@app.get("/api/status")
def status(user: dict = Depends(current_user)):
    todays = today_trades(user["id"])
    daily_pnl = sum((t["pnl"] or 0) for t in todays if t["status"] == "CLOSED")
    return {
        "server_time": datetime.datetime.now().isoformat(),
        "in_entry_window": in_prime_window(datetime.datetime.now().time()),
        "allow_live_trading": ALLOW_LIVE_TRADING,
        "run_live_loop": RUN_LIVE_LOOP,
        "strategy_enabled": bool(user["strategy_enabled"]),
        "live_enabled": bool(user["live_enabled"]),
        "has_broker_credentials": bool(user["broker_vault"]),
        "trades_taken_today": len(todays),
        "open_trades": sum(1 for t in todays if t["status"] == "OPEN"),
        "daily_pnl_closed": round(daily_pnl, 2),
        "guards": {"max_trades_per_day": MAX_TRADES_PER_DAY, "max_concurrent": MAX_CONCURRENT_TRADES,
                   "daily_loss_cap": -MAX_DAILY_LOSS_INR, "profit_lock": DAILY_PROFIT_LOCK_INR},
    }

@app.get("/api/trades")
def trades(user: dict = Depends(current_user)):
    with db() as c:
        rows = c.execute("SELECT * FROM trades WHERE user_id=? ORDER BY id DESC LIMIT 100", (user["id"],)).fetchall()
    return [dict(r) for r in rows]

@app.post("/api/strategy/run-once")
def run_once(demo: bool = False, user: dict = Depends(current_user)):
    return {"actions": run_cycle(user, force_demo=demo)}

_MARKET_CACHE = {"ts": 0.0, "data": None}

@app.get("/api/market")
def market(user: dict = Depends(current_user)):
    """Latest spot + today sparkline closes per index (cached 45s)."""
    now_ts = time.time()
    if _MARKET_CACHE["data"] is not None and now_ts - _MARKET_CACHE["ts"] < 45:
        return _MARKET_CACHE["data"]
    out = {}
    for idx_name, cfg in INDEX_CONFIG.items():
        try:
            raw = fetch_5m(cfg["yahoo_sym"], "5d")
            last_date = raw.index[-1].date()
            today_df = raw[raw.index.date == last_date]
            spot = float(today_df["close"].iloc[-1])
            day_open = float(today_df["open"].iloc[0])
            out[idx_name] = {
                "spot": round(spot, 2),
                "change_pct": round((spot / day_open - 1) * 100, 2) if day_open else 0.0,
                "high": round(float(today_df["high"].max()), 2),
                "low": round(float(today_df["low"].min()), 2),
                "date": str(last_date),
                "bars": [round(float(x), 2) for x in today_df["close"].tail(48)],
            }
        except Exception:
            out[idx_name] = None
    _MARKET_CACHE.update({"ts": now_ts, "data": out})
    return out

@app.get("/api/health")
def health():
    return {"ok": True, "allow_live_trading": ALLOW_LIVE_TRADING, "run_live_loop": RUN_LIVE_LOOP}

@app.get("/manifest.webmanifest")
def manifest():
    return FileResponse(os.path.join(STATIC_DIR, "manifest.webmanifest"), media_type="application/manifest+json")

@app.get("/")
def index():
    return FileResponse(os.path.join(STATIC_DIR, "index.html"))

app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
