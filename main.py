"""
main.py
TPP Trading Server v5.0
The Portfolio Plug — AI Trading Webhook Server

Single-file deployment. Replaces v4.1 main.py entirely.

What changed from v4.1:
  - AM window only: 9:30–10:30 AM ET (PM window removed)
  - 1-min timeframe explicit throughout
  - PMH/PML trusted from TradingView as ground truth
  - Contract pricing: ask $0.75–$1.50/share ($75–$150/contract), ATM→OTM walk
  - Dead ticker requires ALL 3 conditions — "choppy" never a skip reason
  - Mandatory attempt rule removed — only valid setups traded
  - HIGH RISK tier removed — TIER-1 and TIER-2 only
  - Position monitor runs past 10:30 AM if trade is open — no forced flatten
  - Recap posts whenever trade closes, regardless of time
  - 9:45 AM + 10:15 AM status updates (skipped if trade already fired)
  - Zero SPY/QQQ output anywhere
  - Entry signals bypass cooldown (0s) — commentary still 5 min
  - Full gate audit log — every webhook logged with pass/block reason
  - Emergency DM to Junior if stop-loss placement fails
"""

import os
import json
import hmac
import hashlib
import logging
import time as time_module
import threading
from datetime import datetime, date, timedelta, timezone
from datetime import time as dtime
import pytz
import re
import requests
import anthropic as anthropic_sdk
from flask import Flask, request, jsonify

# ── logging ───────────────────────────────────────────────────────────────────
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(name)s] %(levelname)s — %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger("main")

app = Flask(__name__)
log.info(f"TPP Trading Server v5.0 — PID {os.getpid()}")

ET = pytz.timezone("America/New_York")


def _et_utc(day: str, hh: int, mm: int, ss: int = 0) -> str:
    """v14.18 DST-SAFE: ET wall-clock time on `day` -> UTC ISO 'Z' string.
    Before v14.18 these were hardcoded EDT offsets (13:30Z = 9:30), so after
    the Nov 1 clock change the session started at 8:30 AM ET: VWAP/EMAs
    absorbed an hour of pre-market and the pre-market range stopped at 8:29."""
    _d = date.fromisoformat(day)
    _loc = ET.localize(datetime(_d.year, _d.month, _d.day, hh, mm, ss))
    return _loc.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

# ══════════════════════════════════════════════════════════════════════════════
#  CONSTANTS & ENV
# ══════════════════════════════════════════════════════════════════════════════
TICKERS            = [t.strip().upper() for t in
                      os.environ.get("TRADEABLE_TICKERS", "NVDA,TSLA,SPY").split(",") if t.strip()]
TRADEABLE_TICKERS  = set(TICKERS)
# v14.10: swing trades scan a wider universe than day trades — any liquid
# optionable stock. Configurable via SWING_TICKERS env var; defaults to a
# curated list of high-volume, affordable-options names.
_SWING_TICKERS_DEFAULT = "NVDA,TSLA,SPY,QQQ,IWM,AMD,SOFI,PLTR,BAC,AMZN,MSFT,META,JPM,WMT,AAPL,NFLX,GOOGL,BA,XOM"
SWING_TICKERS      = [t.strip().upper() for t in
                      os.environ.get("SWING_TICKERS", _SWING_TICKERS_DEFAULT).split(",") if t.strip()]
WEBHOOK_SECRET     = os.environ.get("WEBHOOK_SECRET", "")
DISCORD_BOT_TOKEN  = os.environ["DISCORD_BOT_TOKEN"]
# Comma-separated list of Discord user IDs — every ID gets every alert/pre-flight DM
JUNIOR_USER_IDS    = [u.strip() for u in
                      os.environ.get("JUNIOR_DISCORD_USER_ID", "").split(",") if u.strip()]
ANTHROPIC_API_KEY  = os.environ["ANTHROPIC_API_KEY"]
TT_BASE            = "https://api.tastytrade.com"
TT_USER            = os.environ["TASTYTRADE_USERNAME"]
TT_PASS            = os.environ["TASTYTRADE_PASSWORD"]
TT_ACCOUNT         = os.environ["TASTYTRADE_ACCOUNT_NUMBER"]
DISCORD_API        = "https://discord.com/api/v10"
CLAUDE_MODEL       = "claude-sonnet-4-6"
MAX_DAILY_CALLS    = 220
MIN_PREMIUM        = float(os.environ.get("PREMIUM_MIN", "0.75"))   # $75/contract floor
MAX_PREMIUM        = float(os.environ.get("PREMIUM_MAX", "1.50"))   # primary band cap
SECONDARY_MAX      = float(os.environ.get("PREMIUM_SECONDARY_MAX", "3.00"))  # fallback band cap
MAX_SPREAD_MID     = float(os.environ.get("MAX_SPREAD_MID", "0.05"))  # spread <= 5% of mid (liquidity rule)
_last_selection_tier = None
MAX_SPREAD         = 0.05   # 5% bid-ask spread cap
FILL_TIMEOUT       = 60     # seconds before cancel on entry
CLOSE_TIMEOUT      = 45     # seconds before market escalation on exit

CHANNEL_IDS = {
    "daily-watchlist":    os.environ.get("DISCORD_CHANNEL_WATCHLIST",  ""),
    "day-trade-signals":  os.environ.get("DISCORD_CHANNEL_DAY_SIGNALS") or os.environ.get("DISCORD_CHANNEL_SIGNALS",    ""),
    "swing-trade-signals": os.environ.get("DISCORD_CHANNEL_SWING_SIGNALS") or os.environ.get("DISCORD_CHANNEL_SWING", ""),
    "profits-and-recaps": os.environ.get("DISCORD_CHANNEL_RECAPS",     ""),
}

MARKET_HOLIDAYS = {
    # 2026
    date(2026,  1,  1), date(2026,  1, 19), date(2026,  2, 16),
    date(2026,  4,  3), date(2026,  5, 25), date(2026,  6, 19),
    date(2026,  7,  3), date(2026,  9,  7), date(2026, 11, 26),
    date(2026, 12, 25),
    # 2027
    date(2027,  1,  1), date(2027,  1, 18), date(2027,  2, 15),
    date(2027,  3, 26), date(2027,  5, 31), date(2027,  6, 18),
    date(2027,  7,  5), date(2027,  9,  6), date(2027, 11, 25),
    date(2027, 12, 24),
}
MARKET_HOLIDAYS_2026 = MARKET_HOLIDAYS   # legacy alias

# Early closes — market shuts 1:00 PM ET (system flattens 12:45, stands down after)
EARLY_CLOSE_DATES = {
    date(2026, 11, 27), date(2026, 12, 24),   # Black Friday, Christmas Eve
    date(2027, 11, 26),                        # Black Friday 2027
}


def _flatten_time(d) -> tuple[int, int]:
    """(hour, minute) of the forced flatten: 12:45 on early-close days, else 15:45."""
    return (12, 45) if d in EARLY_CLOSE_DATES else (15, 45)

FOMC_DECISION_DAYS_2026 = {
    date(2026,  1, 29), date(2026,  3, 19), date(2026,  5,  7),
    date(2026,  6, 18), date(2026,  7, 29), date(2026,  9, 16),
    date(2026, 10, 28), date(2026, 12,  9),
}

# ══════════════════════════════════════════════════════════════════════════════
#  SESSION STATE
# ══════════════════════════════════════════════════════════════════════════════
_TMP_PATH = "/tmp/tpp_v5_session.json"

APP_VERSION = "v14.25"

# ── v11: boot identity, single-scheduler election, heartbeat ──────────────────
import uuid as _uuid
import fcntl as _fcntl

_BOOT_ID        = _uuid.uuid4().hex[:6]
_IMPORT_PID     = os.getpid()
_BOOT_TIME_ET   = datetime.now(ET).strftime("%Y-%m-%d %H:%M:%S ET")
_SCHED_LOCKFILE = "/tmp/tpp_scheduler.lock"
_HEARTBEAT_FILE = "/tmp/tpp_heartbeat.json"
_sched_lock_fd  = None   # held forever by the elected scheduler process


def _try_acquire_scheduler_lock() -> bool:
    """Cross-process election: only ONE process in this container may run the
    scheduler, no matter how many gunicorn workers exist. The flock is held
    for the life of the winning process and dies with it."""
    global _sched_lock_fd
    try:
        fd = open(_SCHED_LOCKFILE, "w")
        _fcntl.flock(fd, _fcntl.LOCK_EX | _fcntl.LOCK_NB)
        fd.write(f"{os.getpid()} {_BOOT_ID}\n")
        fd.flush()
        _sched_lock_fd = fd   # keep the fd (and the lock) alive forever
        return True
    except OSError:
        return False


def _beat_heartbeat():
    try:
        with open(_HEARTBEAT_FILE, "w") as f:
            json.dump({"ts": time_module.time(), "boot_id": _BOOT_ID,
                       "pid": os.getpid()}, f)
    except Exception:
        pass


def _read_heartbeat() -> dict | None:
    try:
        with open(_HEARTBEAT_FILE) as f:
            return json.load(f)
    except Exception:
        return None


# ── v11.1: POSITION SIZING + RISK MODES (was: quantity hardcoded to 1) ────────
# high_vol : 10% of net-liq per trade, 25% max stop  (~2.5% acct risk)
# normal   : 20% of net-liq per trade, 20% max stop  (~4.0% acct risk)
# v13: fixed RISK_MODES retired — allocation now follows the ACCOUNT TIERS
# (see SIZING_TIERS): <$10k -> 10%, $10k-<$20k -> 7.5%, >=$20k -> 5%, stop 20%.
# v13.4 FED-DAY FULL SHUTDOWNS (decisions + minutes releases, 2026–27) —
# hardcoded per Junior's calendar; env NO_TRADE_DATES adds further dates.
FED_SHUTDOWN_DAYS = {
    "2026-07-29",
    # FOMC rate decisions / press conferences
    "2026-09-16", "2026-10-28", "2026-12-09",
    "2027-01-27", "2027-03-17", "2027-04-28", "2027-06-09", "2027-07-28",
    # FOMC minutes releases (2:00 PM ET)
    "2026-08-19", "2026-10-07", "2026-11-18", "2026-12-30",
    "2027-02-17", "2027-04-07", "2027-05-19", "2027-06-30",
    # Ad-hoc high-volatility events (speeches etc. — Sunday scanner adds more)
    "2026-08-28",   # Fed Chair Warsh @ Jackson Hole (all-day symposium, day 2)
}
NO_TRADE_DATES = FED_SHUTDOWN_DAYS | {d.strip() for d in
                  os.environ.get("NO_TRADE_DATES", "").split(",") if d.strip()}
MAX_CONTRACTS  = int(os.environ.get("MAX_CONTRACTS", "10"))
MAX_OTM_PCT    = float(os.environ.get("MAX_OTM_PCT", "0.06"))


def _risk() -> dict:
    cash = _sizing_cash()
    if not cash:
        base = {"alloc": 0.10, "stop": DAY_STOP_PCT, "tier": "Tier 1 (balance unreadable)"}
    else:
        alloc, name = _tier_for(cash)
        base = {"alloc": alloc, "stop": DAY_STOP_PCT, "tier": name}
    # v14.1: protective override — RISK_ALLOC_OVERRIDE env (e.g. "0.10") caps
    # allocation across every tier until removed. Set after big-loss days.
    try:
        _ov = float(os.environ.get("RISK_ALLOC_OVERRIDE", "") or 0)
        if 0 < _ov < base["alloc"]:
            base = {**base, "alloc": _ov, "tier": base["tier"] + f" (capped {_ov:.0%})"}
    except Exception:
        pass
    return base


def _stop_pct() -> float:
    return _risk()["stop"]


ALLOW_TRADE_DATES = {d.strip() for d in os.environ.get("ALLOW_TRADE_DATES", "").split(",") if d.strip()}


def _auto_no_trade_dates() -> set:
    """v14.19: week-ahead scan benches, minus any ALLOW_TRADE_DATES override."""
    try:
        return set(load_state().get("auto_no_trade_dates") or []) - ALLOW_TRADE_DATES
    except Exception:
        return set()


def _no_trade_today() -> bool:
    if datetime.now(ET).date().isoformat() in NO_TRADE_DATES:
        return True
    try:
        return datetime.now(ET).date().isoformat() in _auto_no_trade_dates()
    except Exception:
        return False


_bal_cache: dict = {"ts": 0.0, "cash": None, "nl": None}


def _account_balances() -> tuple[float | None, float | None]:
    """(cash_balance, net_liq) — 60s cache so per-tick calls don't hammer TT."""
    global _bal_cache
    if time_module.time() - _bal_cache["ts"] < 60 and (_bal_cache["cash"] or _bal_cache["nl"]):
        return _bal_cache["cash"], _bal_cache["nl"]
    try:
        r = requests.get(f"{TT_BASE}/accounts/{TT_ACCOUNT}/balances",
                         headers=_tt_headers(), timeout=6)
        if r.status_code == 200:
            d = r.json().get("data", {})
            cash = float(d.get("cash-balance") or 0) or None
            nl   = float(d.get("net-liquidating-value") or 0) or None
            _bal_cache = {"ts": time_module.time(), "cash": cash, "nl": nl}
            return cash, nl
    except Exception as e:
        log.warning(f"balance fetch failed: {e}")
    return _bal_cache["cash"], _bal_cache["nl"]


def _account_net_liq() -> float | None:
    _, nl = _account_balances()
    return nl


def _sizing_cash() -> float | None:
    """Account cash for tier + sizing math (spec: 'available account cash');
    net-liq stands in when cash is unreadable."""
    cash, nl = _account_balances()
    return cash or nl


# v13: ACCOUNT ALLOCATION TIERS (Junior's Intraday Sizing & Risk Specification)
#   <$10k: 10% alloc | $10k–<$20k: 7.5% | >=$20k: 5% — stop fixed 20% at every
#   tier, so max portfolio risk per trade = alloc x stop = 2% / 1.5% / 1% by
#   construction.
SIZING_TIERS = [
    (10_000.0, 0.200, "Tier 1"),   # v13.1 Community-First spec: 20% <$10k
    (20_000.0, 0.100, "Tier 2"),   # 10% $10k-<$20k
    (float("inf"), 0.050, "Tier 3"),
]
# Optional breathing room under each profit-lock rung (0.0 = lock exactly AT
# the milestone per spec; e.g. 0.02 puts the +10% rung's stop at +8%)
LOCK_BUFFER = float(os.environ.get("LOCK_BUFFER_PCT", "0.0"))

# ── v14.12 WIN-RATE OVERHAUL (Oct 5) ─────────────────────────────────────────
# Diagnosis: (1) ~$1 weekly contracts + a -20% stop = stopped by a ~$2 TSLA
# wiggle (Oct 5: 376.50 -> 374.50 retest -> 379.25); (2) profit locked AT +10%
# on the first downtick while losses ran the full stop -> needed ~2/3 winners
# just to break even; (3) the prompt FORBADE passing on chop; (4) no VWAP.
# Every knob below is an env var so it can be tuned without a code push.
DAY_STOP_PCT = float(os.environ.get("DAY_STOP_PCT", "0.20"))
# Risk-normalised sizing: wider stop -> proportionally fewer contracts so the
# DOLLAR risk per trade stays what it was at -20% (alloc x 0.20/stop).
DAY_RISK_NORMALIZE = os.environ.get("DAY_RISK_NORMALIZE", "1") == "1"
RECOVERY_DIP = float(os.environ.get("RECOVERY_DIP_PCT", str(round(DAY_STOP_PCT / 2, 4))))


def _parse_ladder(raw: str) -> list:
    out = []
    for part in (raw or "").split(","):
        try:
            a, b = part.split(":")
            out.append((float(a), float(b)))
        except Exception:
            continue
    out.sort()
    return out or [(0.15, 0.0), (0.25, 0.10), (0.35, 0.20)]


# ── v14.13 BACKTEST-DRIVEN DAY ENGINE (57 real sessions, Sep 8 - Oct 5) ──────
# Cheap ~$1 contracts lost on EVERY setup (spread + decay eat the move); near-
# the-money contracts track the stock. VWAP pullback was the only setup with a
# positive result; opening-range breakouts lost in every version tested.
DAY_ENGINE = os.environ.get("DAY_ENGINE", "lab").lower()              # lab | rules | ai
# v14.23 LAB ENGINE: live trades the setup-lab signals that held up on 60 sessions
# AFTER option costs (Aug 21-Nov 13): TSLA only, BREAKOUT + CONTINUATION, first
# signal per day, stop at the chart level on the STOCK, out at +1R (1 contract) or
# half at +1R / rest +2R (2+), 11:30 time limit. -20% option stop stays at the
# broker as a backstop. SPY/REVERSAL stay paper. v14.24: NVDA live too (Junior).
# v14.24 (Nov 24, Junior): trade NVDA live alongside TSLA — don't limit to one ticker.
LAB_TICKERS = {t.strip().upper() for t in os.environ.get("LAB_TICKERS", "TSLA,NVDA").split(",") if t.strip()}
LAB_SETUPS = {s.strip().upper() for s in os.environ.get("LAB_SETUPS", "BREAKOUT,CONTINUATION").split(",") if s.strip()}
LAB_PRICE_MAX = float(os.environ.get("LAB_PRICE_MAX", "6.00"))     # Junior Nov 16: $6 max
LAB_BUDGET_PCT = float(os.environ.get("LAB_BUDGET_PCT", "0.30"))
LAB_MAX_OTM = float(os.environ.get("LAB_MAX_OTM_PCT", "0.015"))    # near the money only
LAB_MAX_ITM = float(os.environ.get("LAB_MAX_ITM_PCT", "0.02"))
# v14.24 (Nov 24, Junior): a good setup must not be skipped just because the
# near-the-money contracts cost more than $6. Fallback: walk further out of the
# money (up to LAB_FALLBACK_MAX_OTM) and take the CLOSEST strike that is <= $6,
# spread OK and inside budget — i.e. the priciest one that fits, which still
# moves the most with the stock. Floor LAB_FALLBACK_MIN keeps us out of lottery tickets.
LAB_FALLBACK_MAX_OTM = float(os.environ.get("LAB_FALLBACK_MAX_OTM_PCT", "0.05"))
LAB_FALLBACK_MIN = float(os.environ.get("LAB_FALLBACK_MIN", "1.50"))
LAB_SINGLE_EXIT_R = float(os.environ.get("LAB_SINGLE_EXIT_R", "1.0"))
DAY_CONTRACT_MODE = os.environ.get("DAY_CONTRACT_MODE", "itm").lower() # itm | cheap
DAY_ITM_BUDGET_PCT = float(os.environ.get("DAY_ITM_BUDGET_PCT", "0.22"))
DAY_ITM_MAX_DEPTH = int(os.environ.get("DAY_ITM_MAX_DEPTH", "2"))
# v14.16 (Oct 27, Junior): AFFORDABLE contracts. Day contracts were running $5+
# and good setups were skipped because only near-the-money strikes were checked.
# Rule now: any strike from 2 in-the-money out to MAX_OTM_PCT, ask $1.00-$4.00
# (hard max $4.00 = $400), IDEAL $1.00-$3.00, spread <= 7% of mid.
DAY_PRICE_MIN   = float(os.environ.get("DAY_CONTRACT_MIN", "1.00"))
DAY_PRICE_MAX   = float(os.environ.get("DAY_CONTRACT_MAX", "4.00"))
DAY_IDEAL_MIN   = float(os.environ.get("DAY_IDEAL_MIN", "1.00"))
DAY_IDEAL_MAX   = float(os.environ.get("DAY_IDEAL_MAX", "3.00"))
DAY_SPREAD_MAX  = float(os.environ.get("DAY_SPREAD_MAX_MID", "0.07"))
# v14.14 (Oct 6, Junior): NO fixed +20% target — winners run. The broker OCO
# limit leg sits at a far "runner cap" (+100% default) and the step-trail does
# the exiting. New env names on purpose so stale DAY_TARGET_PCT/DAY_LADDER
# values in Render can't silently bring the old +20% cap / +5% trail back.
DAY_TARGET_PCT = float(os.environ.get("DAY_RUNNER_CAP_PCT", "2.00"))
DAY_TRIM_AT = float(os.environ.get("DAY_TRIM_AT", "0.10"))   # sell half here (needs 2+ contracts)
WINDOW_END_ET = os.environ.get("WINDOW_END_ET", "11:30")
CHOP_CIRCUIT = os.environ.get("CHOP_CIRCUIT", "0") == "1"     # 10-min stagnant exit (untested -> off)
PULLBACK_TREND_BARS = int(os.environ.get("PULLBACK_TREND_BARS", "10"))   # of last 12 on one VWAP side


def _win_end() -> tuple:
    try:
        h, m = (int(x) for x in WINDOW_END_ET.split(":"))
        return h, m
    except Exception:
        return 11, 30


def _win_end_label() -> str:
    h, m = _win_end()
    return f"{h}:{m:02d}"


# Ladder: stop to break-even at +10% (+5% at +15%); the +20% target rests at broker.
# v14.14 STEP TRAIL (Junior's spec, Oct 6): +10% -> lock +5% (members take
# half); +15% -> +10%; +20% -> +15% ... +40% -> +35%. From +50% the trail
# WIDENS to give runners room: +50% -> +40%, +60% -> +50%, +70% -> +60% ...
# up to the runner cap. Fewer, bigger steps up top = fewer order replacements.
DAY_TRAIL_START = float(os.environ.get("DAY_TRAIL_START", "0.10"))
DAY_TRAIL_STEP = float(os.environ.get("DAY_TRAIL_STEP", "0.05"))
DAY_TRAIL_GAP = float(os.environ.get("DAY_TRAIL_GAP", "0.05"))
DAY_TRAIL_WIDE_AT = float(os.environ.get("DAY_TRAIL_WIDE_AT", "0.50"))
DAY_TRAIL_WIDE_STEP = float(os.environ.get("DAY_TRAIL_WIDE_STEP", "0.10"))
DAY_TRAIL_WIDE_GAP = float(os.environ.get("DAY_TRAIL_WIDE_GAP", "0.10"))


def _build_day_ladder() -> list:
    out = []
    t = DAY_TRAIL_START
    while t <= DAY_TRAIL_WIDE_AT - DAY_TRAIL_WIDE_STEP + 1e-9 and t < DAY_TARGET_PCT - 1e-9:
        out.append((round(t, 4), round(t - DAY_TRAIL_GAP, 4)))
        t += DAY_TRAIL_STEP
    t = DAY_TRAIL_WIDE_AT
    while t < DAY_TARGET_PCT - 1e-9 and len(out) < 60:
        out.append((round(t, 4), round(t - DAY_TRAIL_WIDE_GAP, 4)))
        t += DAY_TRAIL_WIDE_STEP
    return out


DAY_LADDER = _build_day_ladder()

# v14.14 KEY-LEVEL CHOP GATE (Oct 6 lesson: NVDA put entered 9:49 while price
# chopped inside the pre-market range for 3 hours). If the tape is CHOPPY
# (VWAP/EMA flip-flopping, or a dead-flat 15-min range) and price is inside the
# pre-market range, sit in cash until it breaks out (KEY_HOLD_BARS closes
# through the high/low). A clean trend or reversal inside the range still trades.
KEY_LEVEL_GATE = os.environ.get("KEY_LEVEL_GATE", "1") == "1"
KEY_HOLD_BARS = int(os.environ.get("KEY_HOLD_BARS", "2"))
KEY_BUFFER_PCT = float(os.environ.get("KEY_BUFFER_PCT", "0.0005"))
SIDEWAYS_MAX_RANGE = float(os.environ.get("SIDEWAYS_MAX_RANGE_PCT", "0.0015"))   # 15-min range < 0.15% = dead flat
QUALITY_GATES = os.environ.get("QUALITY_GATES", "1") == "1"
ENTRY_START_ET = os.environ.get("ENTRY_START_ET", "09:40")
CHOP_MAX_VWAP_FLIPS = int(os.environ.get("CHOP_MAX_VWAP_FLIPS", "3"))    # in last 20 bars
CHOP_MAX_EMA_CROSSES = int(os.environ.get("CHOP_MAX_EMA_CROSSES", "2"))  # in last 15 bars


DROUGHT_DAYS = int(os.environ.get("DROUGHT_DAYS", "2"))
DROUGHT_SIZE_SCALE = float(os.environ.get("DROUGHT_SIZE_SCALE", "0.5"))
# v14.18: drought mode used to LOOSEN the setup (shorter trend, chop gate off)
# to force a trade. Off by default now — a drought only shrinks size.
DROUGHT_LOOSEN = os.environ.get("DROUGHT_LOOSEN", "0") == "1"


def _drought_sessions() -> int:
    """Completed trading sessions since the last day-trade entry (bench days
    and holidays don't count). Unknown -> start the count today."""
    try:
        _s = load_state()
        _last = _s.get("last_day_entry_date")
        _today = datetime.now(ET).date()
        if not _last:
            with _state_lock:
                _s2 = load_state()
                _s2.setdefault("last_day_entry_date", _today.isoformat())
                _commit(_s2)
            return 0
        _benched = NO_TRADE_DATES | _auto_no_trade_dates()
        d = date.fromisoformat(_last) + timedelta(days=1)
        n = 0
        while d < _today:
            if d.weekday() < 5 and d not in MARKET_HOLIDAYS and d.isoformat() not in _benched:
                n += 1
            d += timedelta(days=1)
        return n
    except Exception:
        return 0


DAY_MAX_LOSSES = int(os.environ.get("DAY_MAX_LOSSES", "1"))


def _day_loss_limit_hit() -> bool:
    """v14.13: after DAY_MAX_LOSSES losing day trades, no new day entries today."""
    if DAY_MAX_LOSSES <= 0:
        return False
    try:
        res = load_state().get("today_results") or []
        return sum(1 for r in res if not r.get("win")) >= DAY_MAX_LOSSES
    except Exception:
        return False


# v14.20 (Nov 11, Junior): REVERSAL EXCEPTION. Nov 11 SPY: puts stopped out,
# then SPY broke the high of day at 10:48, retested, and ran higher highs /
# higher lows all morning while the one-loss bench had the scanner switched
# off. After the first loss, ONE trade is still allowed: same ticker, opposite
# direction, only on a confirmed break of the session high (calls) / low (puts)
# as it stood at the moment of the loss, a retest that holds, and a push away
# above/below VWAP with 8/21 EMA aligned. Normal size, normal window. When
# that trade closes - win or lose - the day is over (2 losses = hard cap).
REVERSAL_EXCEPTION = os.environ.get("REVERSAL_EXCEPTION", "1") == "1"
REVERSAL_RETEST_PCT = float(os.environ.get("REVERSAL_RETEST_PCT", "0.0015"))  # retest zone above/below level
REVERSAL_FAIL_PCT = float(os.environ.get("REVERSAL_FAIL_PCT", "0.002"))      # close this far back = break failed


def _reversal_available(ticker: str | None = None) -> bool:
    """True while the one reversal shot is armed and unused (and, if given, for this ticker)."""
    if not REVERSAL_EXCEPTION:
        return False
    try:
        s = load_state()
        r = s.get("reversal")
        if not isinstance(r, dict) or r.get("used"):
            return False
        if ticker and r.get("ticker") != ticker:
            return False
        res = s.get("today_results") or []
        return sum(1 for x in res if not x.get("win")) == DAY_MAX_LOSSES
    except Exception:
        return False


def _drought_mode() -> bool:
    return QUALITY_GATES and DROUGHT_DAYS > 0 and _drought_sessions() >= DROUGHT_DAYS


def _day_risk_norm() -> float:
    if not DAY_RISK_NORMALIZE or DAY_STOP_PCT <= 0.20:
        return 1.0
    return round(0.20 / DAY_STOP_PCT, 4)


def _ladder_lock_label(lock: float) -> str:
    return "stop moved to break-even — downside protected" if abs(lock) < 1e-9 \
        else f"{lock:+.0%} locked — gain banked"


def _tier_for(cash: float) -> tuple[float, str]:
    for _ceil, _alloc, _name in SIZING_TIERS:
        if cash < _ceil:
            return _alloc, _name
    return 0.050, "Tier 3"


def _position_size(premium: float, scale: float = 1.0) -> int:
    """v13 SPEC + v14.7 SCALING MATRIX: qty = Floor(cash * tier_alloc * scale
    / (ask * 100)), capped at MAX_CONTRACTS. scale=0.5 for ALL swing positions
    and for 1DTE day contracts (tail-risk / gamma safeguard — the Aug 27
    -43% class); 1.0 for standard multi-DTE day trades. Returns 0 = ABORT:
    allocation rules are never overridden to squeeze in 1 contract."""
    if premium <= 0:
        return 0
    cash = _sizing_cash()
    if not cash:
        log.error("Sizing ABORT: account balance unreadable — refusing to size blind")
        return 0
    r = _risk()
    qty = int((cash * r["alloc"] * scale) // (premium * 100))
    qty = min(qty, MAX_CONTRACTS)
    log.info(f"Sizing [{r['tier']}]: cash=${cash:.0f} alloc={r['alloc']:.1%} "
             f"premium=${premium:.2f} -> {qty} contract(s)"
             + (" — ABORT (exceeds tier allocation)" if qty == 0 else ""))
    return qty
_state: dict = {}


def _blank_state(today: str) -> dict:
    return {
        "trade_count":        0,
        "consecutive_losses": 0,
        "ticker_losses":      {},
        "today_results":      [],
        "circuit_breaker":    False,
        "open_position":      None,
        "last_reset_date":    today,
        "daily_trade_log":    [],
    }


def _save_state(s: dict):
    try:
        with open(_TMP_PATH, "w") as f:
            json.dump(s, f)
    except Exception as e:
        log.warning(f"State save failed: {e}")


# v14.15: keys that live across days. The midnight reset used to build a
# blank state and silently erase the swing paper book (the Oct 8 AAPL/XOM
# paper trades vanished on Oct 9), live swing positions, the swing week
# counter and the shadow log (so the "weekly" scorecard only held Friday).
PERSIST_KEYS = ("swing_positions", "swing_week", "swing_paper", "rev_paper", "shadow_log",
                "journal", "journal_seq", "gate_dm")


def load_state() -> dict:
    global _state
    today = datetime.now(ET).strftime("%Y-%m-%d")
    if _state.get("last_reset_date") == today:
        return _state
    _prev = dict(_state) if _state else {}
    if not _prev:
        try:
            with open(_TMP_PATH) as f:
                _prev = json.load(f) or {}
        except Exception:
            _prev = {}
    # Try disk
    try:
        with open(_TMP_PATH) as f:
            data = json.load(f)
        if data.get("last_reset_date") == today:
            _state = data
            return _state
    except Exception:
        pass
    # Try Render env
    raw = os.environ.get("SESSION_STATE_JSON", "")
    if raw:
        try:
            data = json.loads(raw)
            if data.get("last_reset_date") == today:
                _state = data
                _save_state(_state)
                return _state
        except Exception:
            pass
    log.info(f"New trading day {today} — resetting session state (multi-day books kept)")
    _state = _blank_state(today)
    for _k in PERSIST_KEYS:
        if _prev.get(_k) is not None:
            _state[_k] = _prev[_k]
    _save_state(_state)
    return _state


_state_lock = threading.RLock()


def _commit(s: dict):
    global _state
    with _state_lock:
        _state = s
        _save_state(s)


def _locked_update(mutator):
    """Atomically load -> mutate -> commit under the state lock."""
    with _state_lock:
        s = load_state()
        mutator(s)
        _state_locked_commit = s
        _commit(s)
        return s


def get_trade_count() -> int:
    return load_state()["trade_count"]

def get_circuit_breaker() -> bool:
    return load_state()["circuit_breaker"]

def get_open_position() -> dict | None:
    return load_state()["open_position"]

def is_max_trades_reached() -> bool:
    return load_state()["trade_count"] >= 2

def increment_trade_count():
    with _state_lock:
        s = load_state()
        s["trade_count"] += 1
        log.info(f"Trade count → {s['trade_count']}")
        _commit(s)

def set_open_position(position: dict):
    with _state_lock:
        s = load_state()
        s["open_position"] = position
        _commit(s)

def clear_open_position():
    with _state_lock:
        s = load_state()
        if s.get("open_position"):
            _LAST_CLEARED.clear()
            _LAST_CLEARED.update(pos=dict(s["open_position"]), ts=time_module.time())
        s["open_position"] = None
        _commit(s)

def _post_trade_close_pointer(ticker: str | None, pnl_pct: float | None):
    """v14.6: the play-by-play channel always hears how the story ended —
    one line, recap lives in #day-trade-signals."""
    try:
        post_to_discord(
            "profits-and-recaps",
            f"🏁 **{ticker or 'Trade'} closed** {'' if pnl_pct is None else f'({pnl_pct:+.1%}) '}"
            f"— full recap in #day-trade-signals.")
    except Exception:
        pass


def record_trade_result(win: bool, ticker: str | None = None,
                        pnl_pct: float | None = None, pnl_dollar: float | None = None,
                        direction: str | None = None, exit_reason: str | None = None):
  # v14.13: fold any half-trim already banked on this trade into the result
  try:
    _bk = load_state().get("day_trim_bank")
    if _bk:
        _oq, _hq = int(_bk.get("orig_qty") or 0), int(_bk.get("qty") or 0)
        _bf = float(_bk.get("fill") or 0)
        if pnl_dollar is not None:
            pnl_dollar = round(float(pnl_dollar) + float(_bk.get("usd") or 0), 2)
        if pnl_pct is not None and _oq and _bf:
            _bp = float(_bk.get("usd") or 0) / (_bf * 100 * _hq) if _hq else 0
            pnl_pct = (pnl_pct * (_oq - _hq) + _bp * _hq) / _oq
        if pnl_dollar is not None:
            win = pnl_dollar > 0
        with _state_lock:
            _sx = load_state(); _sx.pop("day_trim_bank", None); _commit(_sx)
  except Exception:
    pass
  _post_trade_close_pointer(ticker, pnl_pct)
  try:
    _jp = load_state().get("open_position")
    if not (_jp and _jp.get("ticker") == ticker):
        _jp = (_LAST_CLEARED.get("pos") if time_module.time() - float(_LAST_CLEARED.get("ts") or 0) < 600
               else None)
    _journal_day_close(_jp, ticker, direction, pnl_pct, pnl_dollar, exit_reason)
  except Exception as _jx:
    log.warning(f"day journal hook failed: {_jx}")
  with _state_lock:
    s = load_state()
    s.setdefault("today_results", []).append(
        {"ticker": ticker or "?", "win": bool(win),
         "pnl_pct": pnl_pct, "pnl_dollar": pnl_dollar})
    if not win and ticker:
        tl = s.setdefault("ticker_losses", {})
        tl[ticker] = int(tl.get(ticker, 0)) + 1
        if direction:
            ld = s.setdefault("ticker_loss_dirs", {})
            ld.setdefault(ticker, [])
            if direction not in ld[ticker]:
                ld[ticker].append(direction)
        log.info(f"Ticker loss recorded: {ticker} {direction or ''} -> {tl[ticker]} "
                 "(same direction locked for the day; opposite needs TIER-1)")
    if win:
        s["consecutive_losses"] = 0
        log.info("Win recorded — loss counter reset")
    else:
        s["consecutive_losses"] += 1
        log.info(f"Loss recorded — consecutive: {s['consecutive_losses']}")
        if s["consecutive_losses"] >= 2:
            s["circuit_breaker"] = True
            log.warning("CIRCUIT BREAKER — 2 consecutive losses, day over")
    s["daily_trade_log"].append({
        "result": "win" if win else "loss",
        "time":   datetime.now(ET).isoformat(),
    })
    _rev_post = None
    try:
        _nl = sum(1 for x in (s.get("today_results") or []) if not x.get("win"))
        if (REVERSAL_EXCEPTION and not win and ticker and direction in ("call", "put")
                and DAY_MAX_LOSSES > 0 and _nl == DAY_MAX_LOSSES and not s.get("reversal")):
            _st = _mkt_structure.get(ticker) or {}
            _rd = "call" if direction == "put" else "put"
            _lvl = _st.get("day_high") if _rd == "call" else _st.get("day_low")
            _cs = _st.get("candles") or []
            if _lvl:
                s["reversal"] = {"ticker": ticker, "lost_dir": direction, "dir": _rd,
                                 "level": round(float(_lvl), 2),
                                 "armed_t": str((_cs[-1].get("t") if _cs else "") or ""),
                                 "armed_at": datetime.now(ET).strftime("%H:%M"), "used": False}
                log.info(f"REVERSAL armed: {ticker} {_rd.upper()}S only, level {_lvl}")
                if _in_window():
                    _rev_post = (
                        f"🔄 **Reversal watch — {ticker}**\n"
                        f"We took the loss on {ticker} {direction.upper()}S. The only trade left today is "
                        f"**{ticker} {_rd.upper()}S** — and only if {ticker} breaks "
                        f"{'above the high' if _rd == 'call' else 'below the low'} of the day "
                        f"(${float(_lvl):.2f}), retests it, and holds. If that doesn't happen by "
                        f"{_win_end_label()}, we're done for the day.")
            else:
                log.warning(f"REVERSAL not armed: no session {'high' if _rd == 'call' else 'low'} for {ticker}")
    except Exception as _rx:
        log.warning(f"reversal arm failed: {_rx}")
    _commit(s)
  if _rev_post:
    try:
        post_to_discord("daily-watchlist", _rev_post)
    except Exception:
        pass


# ══════════════════════════════════════════════════════════════════════════════
#  DISCORD
# ══════════════════════════════════════════════════════════════════════════════
_last_discord_hash: dict[str, str] = {}


def _msg_hash(msg: str) -> str:
    return hashlib.md5(msg.encode()).hexdigest()


_LAST_CHART_ERR = ""


def _render_chart_png(ticker: str, highlight: str = "") -> bytes | None:
    """Render the session 1-min chart for a ticker from OUR OWN structure data:
    price line + volume bars + key levels (PMH/PML/OR) + highlight note.
    Lazy-imports matplotlib so a broken install can never take down trading.
    Returns PNG bytes, or None on any failure — callers always degrade to
    text-only posts."""
    try:
        import io, os as _os
        _os.environ.setdefault("MPLCONFIGDIR", "/tmp/mpl")
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
        from matplotlib import dates as mdates

        st = _mkt_structure.get(ticker) or {}
        candles = st.get("candles") or []
        if len(candles) < 3:
            # Pre-market / fresh boot: structure is empty, but the chart can
            # still be real — pull the morning's 1-min bars straight from
            # Alpaca (pre-market action IS the right 9:15 watchlist chart).
            global _LAST_CHART_ERR
            _attempts = []
            try:
                _day = datetime.now(ET).strftime("%Y-%m-%d")
                for _feed in ("sip", "iex", None):
                    _p = {"timeframe": "1Min", "start": _et_utc(_day, 4, 0), "limit": 1000}
                    if _feed:
                        _p["feed"] = _feed
                    _r = requests.get(
                        f"https://data.alpaca.markets/v2/stocks/{ticker}/bars",
                        headers=_alpaca_headers(), params=_p, timeout=6)
                    _n = len(_r.json().get("bars") or []) if _r.status_code == 200 else 0
                    _attempts.append(f"{_feed or 'default'}:{_r.status_code}/{_n}bars"
                                     + ("" if _r.status_code == 200 else f" {_r.text[:80]}"))
                    if _r.status_code == 200 and _n:
                        candles = [{"t": b["t"], "close": b["c"], "volume": b["v"]}
                                   for b in _r.json()["bars"]]
                        break
            except Exception as _fe:
                _attempts.append(f"exception: {type(_fe).__name__}: {_fe}")
                log.warning(f"chart fallback bars {ticker}: {_fe}")
        if len(candles) < 3:
            _LAST_CHART_ERR = f"no bars: structure=0, fallback=[{'; '.join(_attempts) if '_attempts' in dir() else 'n/a'}]"
            log.error(f"CHART RENDER FAILED for {ticker}: {_LAST_CHART_ERR}")
            return None
        ts, closes, vols = [], [], []
        for c in candles:
            try:
                _t = datetime.fromisoformat(str(c.get("t")).replace("Z", "+00:00")).astimezone(ET)
                ts.append(_t); closes.append(float(c["close"])); vols.append(float(c.get("volume") or 0))
            except Exception:
                continue
        if len(closes) < 3:
            return None

        plt.style.use("dark_background")
        fig, (ax, axv) = plt.subplots(2, 1, figsize=(8, 4.6), dpi=110,
                                      gridspec_kw={"height_ratios": [3, 1]}, sharex=True)
        ax.plot(ts, closes, linewidth=1.6)
        _pmh, _pml = st.get("pm_high"), st.get("pm_low")
        if not (_pmh or _pml):
            try:
                _kl = get_key_levels(ticker)
                _pmh, _pml = _kl.get("pmh"), _kl.get("pml")
            except Exception:
                pass
        levels = [("PMH", _pmh), ("PML", _pml),
                  ("OR-H", st.get("or_high")), ("OR-L", st.get("or_low"))]
        for name, lv in levels:
            if lv:
                ax.axhline(float(lv), linewidth=0.8, linestyle="--", alpha=0.7)
                ax.annotate(f"{name} {float(lv):.2f}", xy=(ts[0], float(lv)),
                            fontsize=7, alpha=0.9, va="bottom")
        axv.bar(ts, vols, width=0.0006)
        axv.set_ylabel("Vol", fontsize=7)
        ax.set_title(f"{ticker} — 1-min session" + (f" | {highlight[:70]}" if highlight else ""),
                     fontsize=9)
        ax.tick_params(labelsize=7); axv.tick_params(labelsize=7)
        ax.xaxis.set_major_formatter(mdates.DateFormatter("%H:%M", tz=ET))
        # tight_layout() deepcopy-recurses on Python 3.14 + older matplotlib —
        # fixed margins avoid that code path entirely on any version
        fig.subplots_adjust(left=0.09, right=0.98, top=0.90, bottom=0.12, hspace=0.18)
        buf = io.BytesIO()
        fig.savefig(buf, format="png")
        plt.close(fig)
        return buf.getvalue()
    except Exception as e:
        import traceback as _tb
        _tail = _tb.format_exc().splitlines()
        _LAST_CHART_ERR = (f"{type(e).__name__}: {e} | trace: "
                           + " || ".join(_tail[1:3] + ["..."] + _tail[-8:]))[:900]
        log.error(f"CHART RENDER FAILED for {ticker}: {_LAST_CHART_ERR}")
        return None


def post_chart_to_discord(channel: str, ticker: str, highlight: str = "",
                          caption: str = "") -> bool:
    """Attach a rendered session chart beneath a text post. Best-effort:
    returns False (and posts nothing) if rendering or upload fails."""
    png = _render_chart_png(ticker, highlight)
    if not png:
        log.error(f"CHART: no PNG produced for {ticker} — see render error above")
        return False
    channel_id = CHANNEL_IDS.get(channel)
    if not channel_id:
        log.error(f"CHART: no channel id for '{channel}'")
        return False
    try:
        import json as _json
        resp = requests.post(
            f"{DISCORD_API}/channels/{channel_id}/messages",
            headers={"Authorization": f"Bot {DISCORD_BOT_TOKEN}"},
            data={"payload_json": _json.dumps(
                {"content": (caption or f"📈 {ticker} — chart for the setup above")
                            + f"\n-# ⚙️ {_BOOT_ID}"})},
            files={"files[0]": (f"{ticker.lower()}_session.png", png, "image/png")},
            timeout=15,
        )
        ok = resp.status_code in (200, 201)
        if ok:
            log.info(f"CHART posted: {ticker} → #{channel} ({len(png)} bytes)")
        else:
            log.error(f"CHART UPLOAD FAILED {resp.status_code} for {ticker} → #{channel}: {resp.text[:300]}"
                      + (" — bot role likely missing ATTACH FILES permission" if resp.status_code == 403 else ""))
        return ok
    except Exception as e:
        log.warning(f"Chart upload error: {e}")
        return False


def post_to_discord(channel: str, message: str) -> bool:
    channel_id = CHANNEL_IDS.get(channel)
    if not channel_id:
        log.error(f"No channel ID for '{channel}'")
        return False
    h = _msg_hash(message)
    if _last_discord_hash.get(channel) == h:
        log.info(f"Dedup skip — identical message to #{channel}")
        return True
    headers = {
        "Authorization": f"Bot {DISCORD_BOT_TOKEN}",
        "Content-Type":  "application/json",
    }
    stamped = f"{message}\n-# ⚙️ {_BOOT_ID}"
    resp = requests.post(
        f"{DISCORD_API}/channels/{channel_id}/messages",
        headers=headers,
        json={"content": stamped},
        timeout=10,
    )
    if resp.status_code in (200, 201):
        _last_discord_hash[channel] = h
        log.info(f"Discord → #{channel}: {message[:80]}…")
        return True
    log.error(f"Discord post failed #{channel}: {resp.status_code} {resp.text}")
    return False


def send_emergency_dm(message: str, prefix: str = "🚨 **TPP ALERT** 🚨"):
    if not JUNIOR_USER_IDS:
        log.warning("JUNIOR_DISCORD_USER_ID not set — cannot DM")
        try:
            post_to_discord("daily-watchlist",
                            "🚨 **SYSTEM ALERT (DM not configured)** — " + message)
        except Exception:
            pass
        return
    headers = {
        "Authorization": f"Bot {DISCORD_BOT_TOKEN}",
        "Content-Type":  "application/json",
    }
    delivered = 0
    for uid in JUNIOR_USER_IDS:
        try:
            dm = requests.post(
                f"{DISCORD_API}/users/@me/channels",
                headers=headers,
                json={"recipient_id": uid},
                timeout=10,
            )
            if dm.status_code not in (200, 201):
                log.error(f"DM channel creation failed for {uid}: {dm.text}")
                continue
            requests.post(
                f"{DISCORD_API}/channels/{dm.json()['id']}/messages",
                headers=headers,
                json={"content": f"{prefix}\n{message}"},
                timeout=10,
            )
            delivered += 1
        except Exception as e:
            log.error(f"DM to {uid} failed: {e}")
    if delivered == 0:
        try:
            post_to_discord("daily-watchlist",
                            "🚨 **SYSTEM ALERT (DM delivery failed)** — " + message)
        except Exception:
            pass
    log.warning(f"Emergency DM sent to {delivered}/{len(JUNIOR_USER_IDS)} recipient(s)")


# ══════════════════════════════════════════════════════════════════════════════
#  GATE CHECKS
# ══════════════════════════════════════════════════════════════════════════════
_last_entry_signal: dict[str, datetime]    = {}
_last_commentary:   dict[str, datetime]    = {}
COMMENTARY_COOLDOWN = 300  # 5 minutes


def _gate_market_day() -> tuple[bool, str]:
    today = datetime.now(ET).date()
    if today.weekday() >= 5:
        return False, f"weekend ({today.strftime('%A')})"
    if today in MARKET_HOLIDAYS_2026:
        return False, f"market holiday ({today})"
    return True, "ok"


def _gate_window() -> tuple[bool, str]:
    """Gates NEW entries only. Does not affect position monitoring."""
    now    = datetime.now(ET)
    open_  = now.replace(hour=9,  minute=30, second=0, microsecond=0)
    _eh, _em = _win_end()
    close_ = now.replace(hour=_eh, minute=_em, second=0, microsecond=0)
    if open_ <= now <= close_:
        return True, "ok"
    return False, f"outside 9:30–{_win_end_label()} AM window ({now.strftime('%H:%M ET')})"


def _gate_ticker(ticker: str) -> tuple[bool, str]:
    if ticker in TRADEABLE_TICKERS:
        return True, "ok"
    return False, f"{ticker} not in whitelist {TRADEABLE_TICKERS}"


def _gate_blackout() -> tuple[bool, str]:
    today = datetime.now(ET).date()
    if today in FOMC_DECISION_DAYS_2026:
        return False, "FOMC decision day — full day halt"
    if os.environ.get("MANUAL_BLACKOUT", "0").strip() == "1":
        return False, "manual blackout active"
    return True, "ok"


def _gate_circuit_breaker() -> tuple[bool, str]:
    if get_circuit_breaker():
        return False, "circuit breaker — 2 consecutive losses today"
    return True, "ok"


def _gate_max_trades() -> tuple[bool, str]:
    if is_max_trades_reached():
        return False, f"max trades reached ({get_trade_count()}/2)"
    return True, "ok"


def _gate_open_position() -> tuple[bool, str]:
    pos = get_open_position()
    if pos:
        return False, f"position already open: {pos.get('occ_symbol')}"
    return True, "ok"


def _gate_cooldown(ticker: str, signal_type: str) -> tuple[bool, str]:
    now = datetime.now(ET)
    if signal_type == "entry":
        _last_entry_signal[ticker] = now
        return True, "entry signals bypass cooldown"
    last = _last_commentary.get(ticker)
    if last:
        elapsed = (now - last).total_seconds()
        if elapsed < COMMENTARY_COOLDOWN:
            return False, f"commentary cooldown — {int(COMMENTARY_COOLDOWN - elapsed)}s left"
    _last_commentary[ticker] = now
    return True, "ok"


EARNINGS_BLACKOUT = os.environ.get("EARNINGS_BLACKOUT", "NVDA:2026-08-26")
_earnings_set = {p.strip().upper() for p in EARNINGS_BLACKOUT.split(",") if p.strip()}


def _next_trading_day(d: date) -> date:
    n = d + timedelta(days=1)
    while n.weekday() >= 5 or n in MARKET_HOLIDAYS:
        n += timedelta(days=1)
    return n


def _gate_earnings(ticker: str) -> tuple[bool, str]:
    """v14.1: blocks a ticker on its earnings-report session AND the next
    trading session (the post-earnings reaction day — Aug 27's -$236 lesson:
    the gap day is the most violent tape of the quarter, not a normal day)."""
    today = datetime.now(ET).date()
    entries = _earnings_set | set(load_state().get("auto_earnings_blackout") or [])
    for entry in entries:
        try:
            tk, ds = entry.split(":")
            if tk.strip().upper() != ticker.upper():
                continue
            ed = datetime.strptime(ds.strip(), "%Y-%m-%d").date()
            if today == ed:
                return False, f"earnings blackout ({entry})"
            if today == _next_trading_day(ed):
                return False, f"earnings blackout ({entry} +1: post-earnings reaction day)"
        except Exception:
            continue
    return True, "ok"


_broker_pos_cache = (0.0, [])


def _tt_open_option_positions() -> list:
    """Live option positions at the broker — the ground truth the gates trust."""
    global _broker_pos_cache
    ts, cached = _broker_pos_cache
    if time_module.time() - ts < 20:
        return cached
    try:
        resp = requests.get(
            f"{TT_BASE}/accounts/{TT_ACCOUNT}/positions",
            headers=_tt_headers(), timeout=6,
        )
        if resp.status_code != 200:
            log.warning(f"broker positions check -> {resp.status_code}")
            return cached
        items = resp.json().get("data", {}).get("items", []) or []
        live = [i for i in items
                if "option" in str(i.get("instrument-type", "")).lower()
                and abs(float(i.get("quantity") or 0)) > 0]
        _broker_pos_cache = (time_module.time(), live)
        return live
    except Exception as e:
        log.warning(f"broker positions check failed: {e}")
        return cached


def _occ_expiry_dte(occ: str) -> tuple[str | None, int | None, str | None]:
    """Parse an OCC symbol -> (YYYY-MM-DD expiry, days-to-expiry, 'call'/'put')."""
    try:
        m = re.match(r"([A-Z]+)(\d{6})([CP])\d{8}$", occ.replace(" ", "").upper())
        if not m:
            return None, None, None
        ds, cp = m.group(2), m.group(3)
        exp = datetime.strptime("20" + ds, "%Y%m%d").date()
        return exp.isoformat(), (exp - datetime.now(ET).date()).days, ("call" if cp == "C" else "put")
    except Exception:
        return None, None, None


SWING_ADOPT_MIN_DTE = int(os.environ.get("SWING_ADOPT_MIN_DTE", "14"))


def _adopt_as_swing(item: dict) -> bool:
    """v14.5: a long-dated broker position after a restart is a SWING — rebuild
    its swing record and re-arm the GTC bracket. Without this, day-adoption
    would 3:45-flatten a 90-day hold."""
    occ = str(item.get("symbol", "")).strip()
    qty = int(float(item.get("quantity") or 0))
    basis = float(item.get("average-open-price") or 0)
    exp_iso, dte, direction = _occ_expiry_dte(occ)
    if not exp_iso or qty <= 0 or basis <= 0:
        return False
    und = re.match(r"[A-Z]+", occ.replace(" ", ""))
    plist = _swing_positions()
    if any(p.get("occ_symbol") == occ for p in plist):
        return True
    _tt_sweep_closing_orders(occ)
    oco_id, _ = place_oco_bracket(occ, basis, qty,
                                  trigger_override=_tick(basis * 0.60),
                                  target_override=_tick(basis * 2.0), tif="GTC")
    if not oco_id:
        send_emergency_dm(f"SWING ADOPTION {occ}: GTC bracket re-arm FAILED — "
                          f"software stops only. Check the broker.",
                          prefix="🚨 **TPP PROTECTION ALERT** 🚨")
    plist.append({"occ_symbol": occ, "ticker": und.group(0) if und else "?",
                  "direction": direction, "qty": qty, "fill_price": basis,
                  "expiry": exp_iso, "entry_ts": time_module.time() - 86400,
                  "oco_id": oco_id, "peak_pnl": 0.0, "trough_pnl": 0.0,
                  "stage": 0, "floor": _tick(basis * 0.60), "trimmed": False,
                  "milestones": [], "recovery": False, "candle_ref": None,
                  "entry_date": datetime.now(ET).date().isoformat()})
    _swing_save_positions(plist)
    log.critical(f"[{_BOOT_ID}] SWING-ADOPTED {occ} (DTE {dte}) basis ${basis:.2f} "
                 f"— swing management + GTC bracket reattached")
    post_to_discord("profits-and-recaps",
                    f"♻️ **Swing reattached after restart** — {_fmt_occ(occ)} "
                    f"(basis ${basis:.2f} × {qty}). GTC bracket re-armed; candle-close "
                    f"stop, trail, and trim all active. Nothing was left unmanaged.")
    return True


def _adopt_broker_positions():
    """v11 boot step: the broker is ground truth. If the account holds an open
    option position that this process's state doesn't know about (orphaned by a
    restart/redeploy), adopt it so the monitor, trailing stop, and 3:45 flatten
    reattach. Never again does a restart leave a live position unmanaged.
    v14.5: positions are CLASSIFIED first — long-dated (DTE >= SWING_ADOPT_MIN_DTE)
    go to the swing store; only short-dated ones become day positions."""
    try:
        s = load_state()
        live = _tt_open_option_positions()
        if not live:
            return
        # v14.5: peel off swing-class positions first (any number, up to cap)
        remaining = []
        for item in live:
            occ_i = str(item.get("symbol", "")).strip()
            _, dte_i, _ = _occ_expiry_dte(occ_i)
            if dte_i is not None and dte_i >= SWING_ADOPT_MIN_DTE:
                if not _adopt_as_swing(item):
                    remaining.append(item)
            else:
                remaining.append(item)
        live = remaining
        if s.get("open_position"):
            return
        if not live:
            return
        if len(live) > 1:
            log.critical(f"[{_BOOT_ID}] ADOPTION SKIPPED — broker shows "
                         f"{len(live)} open option positions; manual review needed")
            post_to_discord("daily-watchlist",
                            "⚠️ System reattached after restart and found multiple "
                            "open positions at the broker — holding off on automation, "
                            "manual review in progress.")
            return
        item = live[0]
        occ  = str(item.get("symbol", "")).strip()
        qty  = float(item.get("quantity") or 0)
        if qty <= 0 or not occ:
            log.critical(f"[{_BOOT_ID}] ADOPTION SKIPPED — unsupported position "
                         f"(qty={qty}, symbol={occ!r})")
            return
        # underlying ticker = leading alpha chars of the OCC symbol
        und = re.match(r"[A-Z]+", occ.replace(" ", ""))
        ticker = und.group(0) if und else "?"
        basis = float(item.get("average-open-price") or 0)
        if basis <= 0:
            q = _live_option_quote(occ)
            basis = float((q or {}).get("bid") or 0) or 0.01
        direction = "short" if ("P" in occ.replace(" ", "")[-9:]) else "long"
        set_open_position({
            "ticker":        ticker,
            "direction":     direction,
            "occ_symbol":    occ,
            "qty":           int(qty),
            "fill_price":    basis,
            "oco_id":        (_tt_sweep_closing_orders(occ) is not None
                              and place_oco_bracket(occ, basis, int(qty))[0]),
            "stop_order_id": None,
            "floor_trigger": round(basis * (1 - _stop_pct()), 2),
            "target_price":  round(basis * (1 + DAY_TARGET_PCT), 2),
            "peak_pnl":      0.0,
            "entry_time":    datetime.now(ET).isoformat(),
            "adopted":       True,
        })
        log.critical(f"[{_BOOT_ID}] ADOPTED broker position {occ} basis ${basis:.2f} "
                     "— monitor/trailing/3:45 flatten reattached")
        if not (load_state().get("open_position") or {}).get("oco_id"):
            send_emergency_dm(
                f"ADOPTION: could not arm a fresh bracket for {occ} — software hard "
                f"stop is the only floor. Check the broker NOW.",
                prefix="🚨 **TPP PROTECTION ALERT** 🚨")
        post_to_discord("daily-watchlist",
                        f"♻️ Reattached to open position **{_fmt_occ(occ)}** after a "
                        f"restart — managing per playbook (step-trail stop, "
                        f"3:45 ET flatten).")
    except Exception as e:
        log.critical(f"[{_BOOT_ID}] Position adoption failed: {e}")


def _gate_whipsaw(ticker: str, signal_type: str) -> tuple[bool, str]:
    """Chop day detector: if any single anchor has been crossed 4+ times
    in-window, the level structure is saw-toothing — entries off this ticker
    are done for the day."""
    if signal_type == "entry":
        st = _mkt_structure.get(ticker) or {}
        cc = st.get("cross_counts") or {}
        if cc:
            worst_level, worst_n = max(cc.items(), key=lambda kv: kv[1])
            if worst_n >= 4:
                return False, (f"{ticker} chop-locked — {worst_level} crossed "
                               f"{worst_n}x in-window (whipsaw day)")
    return True, "clear"


def _gate_ticker_lockout(ticker: str, signal_type: str, direction: str | None = None) -> tuple[bool, str]:
    """v12: directional. A loss on calls locks CALLS on that ticker for the day;
    puts stay eligible (and vice versa) — but re-entry needs TIER-1 conviction,
    enforced post-decision in execute path."""
    if signal_type == "entry":
        s = load_state()
        loss_dirs = (s.get("ticker_loss_dirs") or {}).get(ticker, [])
        if direction and direction in loss_dirs:
            return False, (f"{ticker} {direction.upper()}S locked out — lost on this "
                           f"direction today (opposite direction still eligible at TIER-1)")
        if not direction and int((s.get("ticker_losses") or {}).get(ticker, 0)) >= 2:
            return False, f"{ticker} locked out — two losses today"
    return True, "clear"


def _gate_no_trade_date(signal_type: str) -> tuple[bool, str]:
    if signal_type == "entry" and _no_trade_today():
        return False, f"no-trade date (FOMC/high-risk day) — entries disabled"
    return True, "clear"


def _gate_broker_flat(signal_type: str) -> tuple[bool, str]:
    """Entries require the BROKER to show no open option positions — state files
    can lie (orphans), the broker cannot. Kills stacking permanently, including
    across overlapping instances during deploys."""
    if signal_type != "entry":
        return True, "n/a"
    live = _tt_open_option_positions()
    if live:
        syms = ", ".join(_fmt_occ(str(p.get("symbol", "?"))) for p in live[:3])
        return False, f"broker shows {len(live)} open position(s): {syms}"
    return True, "flat"


def all_gates_pass(ticker: str, signal_type: str = "entry", direction: str | None = None,
                   reversal: bool = False) -> bool:
    checks = [
        ("market_day",      _gate_market_day),
        ("window",          _gate_window),
        ("ticker",          lambda: _gate_ticker(ticker)),
        ("earnings",        lambda: _gate_earnings(ticker)),
        ("no_trade_date",   lambda: _gate_no_trade_date(signal_type)),
        ("ticker_lockout",  lambda: _gate_ticker_lockout(ticker, signal_type, direction)),
        ("whipsaw",         lambda: _gate_whipsaw(ticker, signal_type)),
        ("blackout",        _gate_blackout),
        ("broker_flat",     lambda: _gate_broker_flat(signal_type)),
        ("circuit_breaker", _gate_circuit_breaker),
        ("max_trades",      lambda: ((True, "reversal exception")
                                     if reversal and _reversal_available(ticker)
                                     else _gate_max_trades())),
        ("open_position",   _gate_open_position),
        ("cooldown",        lambda: _gate_cooldown(ticker, signal_type)),
    ]
    for name, fn in checks:
        passed, reason = fn()
        if not passed:
            log.info(f"GATE BLOCKED [{ticker}] [{signal_type}] — {name}: {reason}")
            return False
    log.info(f"GATE PASSED [{ticker}] [{signal_type}] — all clear → Claude")
    return True


def _in_window() -> bool:
    now = datetime.now(ET)
    _eh, _em = _win_end()
    return (9, 30) <= (now.hour, now.minute) < (_eh, _em)


# ══════════════════════════════════════════════════════════════════════════════
#  TASTYTRADE CLIENT
# ══════════════════════════════════════════════════════════════════════════════
_tt_token        = None
_tt_token_expiry = None


def _tt_get_token() -> str:
    """OAuth2 refresh-token flow (v4.1 method). Password sessions fail on servers."""
    global _tt_token, _tt_token_expiry
    now = datetime.now(ET)
    if _tt_token and _tt_token_expiry and now < _tt_token_expiry:
        return _tt_token
    resp = requests.post(
        f"{TT_BASE}/oauth/token",
        json={
            "grant_type":    "refresh_token",
            "refresh_token": os.environ["TASTYTRADE_REFRESH_TOKEN"],
            "client_id":     os.environ["TASTYTRADE_CLIENT_ID"],
            "client_secret": os.environ["TASTYTRADE_CLIENT_SECRET"],
        },
        headers={"Content-Type": "application/json"},
        timeout=10,
    )
    if resp.status_code != 200:
        raise RuntimeError(f"Tastytrade OAuth failed {resp.status_code}: {resp.text}")
    body             = resp.json()
    _tt_token        = body["access_token"]
    expires_in       = int(body.get("expires_in", 900))
    _tt_token_expiry = now + timedelta(seconds=max(expires_in - 120, 300))
    log.info("Tastytrade access token refreshed — LIVE mode | Account: " + TT_ACCOUNT)
    return _tt_token


def _tt_headers() -> dict:
    return {"Authorization": "Bearer " + _tt_get_token(), "Content-Type": "application/json"}


def _swing_pick_expiry(ticker: str) -> str | None:
    """Nearest monthly expiration 90–365 days out, from the live chain."""
    try:
        resp = requests.get(f"{TT_BASE}/option-chains/{ticker}/nested",
                            headers=_tt_headers(), timeout=10)
        if resp.status_code != 200:
            return None
        today = datetime.now(ET).date()
        cands = []
        for it in resp.json().get("data", {}).get("items", []):
            for exp in it.get("expirations", []):
                ds = exp.get("expiration-date")
                try:
                    d = datetime.strptime(ds, "%Y-%m-%d").date()
                except Exception:
                    continue
                dte = (d - today).days
                if max(SWING_DTE_MIN, 60) <= dte <= SWING_DTE_MAX:
                    cands.append((dte, ds))
        if not cands:
            return None
        return sorted(cands)[0][1]      # nearest qualifying
    except Exception as e:
        log.warning(f"swing expiry pick failed {ticker}: {e}")
        return None


def _option_quotes_bulk(occs: list) -> dict:
    """v14.14: many option NBBOs in one Alpaca call (100 symbols per request).
    Returns {compact_symbol: {"bid":, "ask":}}."""
    out = {}
    key = os.environ.get("ALPACA_API_KEY", "")
    sec = os.environ.get("ALPACA_API_SECRET") or os.environ.get("ALPACA_SECRET_KEY", "")
    syms = [o.replace(" ", "") for o in occs if o]
    for i in range(0, len(syms), 100):
        chunk = syms[i:i + 100]
        try:
            r = requests.get("https://data.alpaca.markets/v1beta1/options/quotes/latest",
                             headers={"APCA-API-KEY-ID": key, "APCA-API-SECRET-KEY": sec},
                             params={"symbols": ",".join(chunk)}, timeout=8)
            if r.status_code == 200:
                for k, q in (r.json().get("quotes") or {}).items():
                    out[k] = {"bid": q.get("bp"), "ask": q.get("ap")}
            else:
                log.warning(f"bulk option quotes http {r.status_code}")
        except Exception as e:
            log.warning(f"bulk option quotes failed: {e}")
    return out


def _swing_budget_cap() -> float | None:
    """Largest premium the half-size swing allocation can buy 1 contract of."""
    cap = None
    for c in range(5, 2001, 5):
        p = c / 100.0
        try:
            if _position_size(p, scale=0.5) >= 1:
                cap = p
            else:
                break
        except Exception:
            return None
    return cap


SWING_DELTA_MIN    = float(os.environ.get("SWING_AFFORD_DELTA_MIN", "0.25"))  # v14.16: was 0.35 — reach cheaper strikes
SWING_DELTA_MAX    = float(os.environ.get("SWING_DELTA_MAX", "0.55"))
SWING_DELTA_TARGET = float(os.environ.get("SWING_DELTA_TARGET", "0.45"))
SWING_PICK_DTE_MIN = int(os.environ.get("SWING_PICK_DTE_MIN", "30"))
SWING_PICK_DTE_MAX = int(os.environ.get("SWING_PICK_DTE_MAX", "60"))
SWING_PAPER_PREMIUM_MAX = float(os.environ.get("SWING_PAPER_PREMIUM_MAX", "15.00"))  # v14.16: no longer used
# v14.16 (Oct 27, Junior): swing contracts were $11.85 — unaffordable. Hard max
# $7.00 ($700) for paper AND live; IDEAL $3.00-$5.00 preferred; spread <= 7%.
SWING_HARD_MAX     = float(os.environ.get("SWING_CONTRACT_MAX", "7.00"))
SWING_IDEAL_MIN    = float(os.environ.get("SWING_IDEAL_MIN", "3.00"))
SWING_IDEAL_MAX    = float(os.environ.get("SWING_IDEAL_MAX", "5.00"))


def _norm_cdf(x: float) -> float:
    import math
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def _bs_price(spot, k, t, vol, call, r=0.04):
    import math
    if t <= 0 or vol <= 0:
        return max(0.0, (spot - k) if call else (k - spot))
    d1 = (math.log(spot / k) + (r + vol * vol / 2) * t) / (vol * math.sqrt(t))
    d2 = d1 - vol * math.sqrt(t)
    if call:
        return spot * _norm_cdf(d1) - k * math.exp(-r * t) * _norm_cdf(d2)
    return k * math.exp(-r * t) * _norm_cdf(-d2) - spot * _norm_cdf(-d1)


def _bs_delta(spot: float, k: float, dte: int, mid: float, call: bool, r: float = 0.04) -> float | None:
    """v14.15: option delta (0..1, puts as absolute value) from the option's
    own mid price — implied vol by bisection, then Black-Scholes delta.
    Used when the data feed doesn't send greeks."""
    import math
    try:
        t = max(dte, 1) / 365.0
        if mid <= 0 or spot <= 0 or k <= 0:
            return None
        lo, hi = 0.01, 5.0
        if _bs_price(spot, k, t, hi, call, r) < mid:
            return 1.0 if ((spot > k) if call else (spot < k)) else None
        for _ in range(60):
            m = (lo + hi) / 2
            if _bs_price(spot, k, t, m, call, r) > mid:
                hi = m
            else:
                lo = m
        vol = (lo + hi) / 2
        d1 = (math.log(spot / k) + (r + vol * vol / 2) * t) / (vol * math.sqrt(t))
        return round(_norm_cdf(d1) if call else 1.0 - _norm_cdf(d1), 3)
    except Exception:
        return None


def _option_snapshots_bulk(occs: list) -> dict:
    """v14.15: quotes + greeks (delta) in one Alpaca call where available.
    Falls back to plain quotes. {compact: {"bid":, "ask":, "delta": float|None}}"""
    out = {}
    key = os.environ.get("ALPACA_API_KEY", "")
    sec = os.environ.get("ALPACA_API_SECRET") or os.environ.get("ALPACA_SECRET_KEY", "")
    syms = [o.replace(" ", "") for o in occs if o]
    for i in range(0, len(syms), 100):
        chunk = syms[i:i + 100]
        try:
            r = requests.get("https://data.alpaca.markets/v1beta1/options/snapshots",
                             headers={"APCA-API-KEY-ID": key, "APCA-API-SECRET-KEY": sec},
                             params={"symbols": ",".join(chunk), "feed": "opra"}, timeout=8)
            if r.status_code == 200:
                for k, sn in (r.json().get("snapshots") or {}).items():
                    q = sn.get("latestQuote") or {}
                    g = sn.get("greeks") or {}
                    dl = g.get("delta")
                    out[k] = {"bid": q.get("bp"), "ask": q.get("ap"),
                              "delta": abs(float(dl)) if dl is not None else None}
        except Exception as e:
            log.warning(f"option snapshots failed: {e}")
    missing = [s for s in syms if s not in out or not out[s].get("ask")]
    if missing:
        for k, q in _option_quotes_bulk(missing).items():
            out[k] = {"bid": q.get("bid"), "ask": q.get("ask"), "delta": None}
    return out


def swing_select_contract(ticker: str, direction: str, diag: dict | None = None,
                          enforce_budget: bool = True) -> tuple:
    """v14.15 DELTA-FIRST swing contract finder (the PLTR lesson).
    The old finder walked out to 25% OTM on 120-day expiries until something
    was cheap — AAPL $400C with the stock at $341 — so the option barely moved
    when the stock did. Now:
      * expiries 30-60 days out (closest to 45 first), 30-90 only if none
      * the contract must move 0.35-0.55 per $1 of stock (delta), closest to 0.45
      * premium band + spread rules as before; live entries must also fit the
        half-size budget. If nothing in the delta band is affordable the ticker
        is SKIPPED — we never drop to a far-out strike just to fit the budget.
    enforce_budget=False (paper test) ignores the budget/band cap so setups
    get tested on the RIGHT contract; the paper record notes affordability.
    Returns (occ, strike, ask, expiry)."""
    d = diag if diag is not None else {}
    reasons = {"no_quote": 0, "delta_out": 0, "over_band_max": 0, "over_budget": 0,
               "wide_spread": 0, "under_band_min": 0}
    samples = {k: [] for k in reasons}
    pmax = SWING_HARD_MAX   # v14.16: $7 cap applies to paper tests too
    d.update(ticker=ticker, direction=direction, reasons=reasons, rejected_samples=samples,
             band=[SWING_PREMIUM_MIN, pmax], max_spread_pct=SWING_MAX_SPREAD,
             delta_band=[SWING_DELTA_MIN, SWING_DELTA_MAX], otm_cap_pct=SWING_MAX_OTM)
    spot = _spot_price(ticker)
    d["spot"] = spot
    if not spot:
        d["result"] = "no spot price"
        return None, None, None, None
    d["budget_cap_per_contract"] = _swing_budget_cap()
    call = direction == "call"
    try:
        resp = requests.get(f"{TT_BASE}/option-chains/{ticker}/nested",
                            headers=_tt_headers(), timeout=10)
        if resp.status_code != 200:
            d["result"] = f"option chain http {resp.status_code}"
            return None, None, None, None
        today = datetime.now(ET).date()
        exps = {}
        for it in resp.json().get("data", {}).get("items", []):
            for exp in it.get("expirations", []):
                ds = exp.get("expiration-date")
                try:
                    dte = (datetime.strptime(ds, "%Y-%m-%d").date() - today).days
                except Exception:
                    continue
                smap = exps.setdefault(ds, {"dte": dte, "strikes": {}})["strikes"]
                for st_ in exp.get("strikes", []):
                    try:
                        k = float(st_.get("strike-price"))
                        o = st_.get("call") if call else st_.get("put")
                        if o:
                            smap[k] = o
                    except Exception:
                        continue
        mid_dte = (SWING_PICK_DTE_MIN + SWING_PICK_DTE_MAX) / 2.0
        pool = [(v["dte"], ds) for ds, v in exps.items()
                if SWING_PICK_DTE_MIN <= v["dte"] <= SWING_PICK_DTE_MAX]
        if not pool:
            pool = [(v["dte"], ds) for ds, v in exps.items()
                    if SWING_PICK_DTE_MIN <= v["dte"] <= max(90, SWING_PICK_DTE_MAX)]
        pool.sort(key=lambda x: abs(x[0] - mid_dte))
        order = pool[:3]
        d["expiries_tried"] = []
        best = None
        for dte, ds in order:
            smap = exps[ds]["strikes"]
            lo_k, hi_k = spot * 0.85, spot * (1 + min(SWING_MAX_OTM, 0.15))
            if not call:
                lo_k, hi_k = spot * (1 - min(SWING_MAX_OTM, 0.15)), spot * 1.15
            side = sorted(k for k in smap if lo_k <= k <= hi_k)
            d["expiries_tried"].append({"expiry": ds, "dte": dte, "strikes_checked": len(side)})
            quotes = _option_snapshots_bulk([smap[k] for k in side])
            for k in side:
                occ = smap[k]
                q = quotes.get(occ.replace(" ", "")) or {}
                ask = float(q.get("ask") or 0)
                bid = float(q.get("bid") or 0)
                if ask <= 0 or bid <= 0:
                    reasons["no_quote"] += 1
                    continue
                mid = (ask + bid) / 2.0
                spr = (ask - bid) / mid if mid > 0 else 9.9
                dl = q.get("delta")
                if dl is None:
                    dl = _bs_delta(spot, k, dte, mid, call)
                row = {"occ": occ, "strike": k, "expiry": ds, "dte": dte, "bid": bid, "ask": ask,
                       "spread_pct": round(spr, 3), "delta": dl,
                       "otm_pct": round(((k - spot) if call else (spot - k)) / spot, 3)}
                why = None
                if dl is None or not (SWING_DELTA_MIN <= dl <= SWING_DELTA_MAX):
                    why = "delta_out"
                elif ask < SWING_PREMIUM_MIN:
                    why = "under_band_min"
                elif ask > pmax:
                    why = "over_band_max"
                elif enforce_budget and _position_size(ask, scale=0.5) == 0:
                    why = "over_budget"
                elif spr > SWING_MAX_SPREAD:
                    why = "wide_spread"
                if why:
                    reasons[why] += 1
                    if why != "delta_out" or (dl is not None and abs(dl - SWING_DELTA_TARGET) < 0.15):
                        samples[why] = (samples[why] + [row])[-2:]
                    continue
                in_ideal = SWING_IDEAL_MIN <= ask <= SWING_IDEAL_MAX
                score = (0.0 if in_ideal else 1.0) + abs(dl - SWING_DELTA_TARGET) + abs(dte - mid_dte) / 300.0
                row["band"] = "ideal" if in_ideal else "affordable"
                if best is None or score < best[0]:
                    best = (score, row)
        if best:
            row = best[1]
            d["result"] = "ok"
            d["pick"] = row
            log.info(f"SWING contract {row['occ']} ask {row['ask']} exp {row['expiry']} "
                     f"({row['dte']} DTE, delta {row['delta']}, {row['otm_pct']:+.0%} OTM)")
            return row["occ"], row["strike"], row["ask"], row["expiry"]
        d["result"] = "none"
        log.info(f"SWING: no qualifying contract for {ticker} {direction} — {reasons}")
        return None, None, None, None
    except Exception as e:
        d["result"] = f"error {e}"
        log.warning(f"swing_select_contract {ticker}: {e}")
        return None, None, None, None


def _swing_diag_line(d: dict) -> str:
    """One readable line explaining a failed contract search."""
    r = d.get("reasons") or {}
    bits = []
    lbl = {"over_band_max": "over $" + format(SWING_HARD_MAX, ".2f") + " max",
           "over_budget": "over budget (max ~$" + format(d.get("budget_cap_per_contract") or 0, ".2f") + "/contract)",
           "wide_spread": "spread > " + format(SWING_MAX_SPREAD, ".0%") + " of mid",
           "no_quote": "no quote", "under_band_min": "under $" + format(SWING_PREMIUM_MIN, ".2f"),
           "delta_out": "delta outside " + format(SWING_DELTA_MIN, ".2f") + "-" + format(SWING_DELTA_MAX, ".2f")}
    for k, n in r.items():
        if n:
            bits.append(f"{n} {lbl.get(k, k)}")
    cheapest = None
    for k in ("over_budget", "over_band_max", "wide_spread", "delta_out"):
        for row in (d.get("rejected_samples") or {}).get(k) or []:
            if cheapest is None or row["ask"] < cheapest["ask"]:
                cheapest = dict(row, why=lbl.get(k, k))
    out = (f"{d.get('result')}: " + (", ".join(bits) or "no strikes in range")
           + f" (delta {SWING_DELTA_MIN:.2f}-{SWING_DELTA_MAX:.2f}, "
           + ", ".join(f"{e['dte']}DTE" for e in (d.get("expiries_tried") or [])) + ")")
    if cheapest:
        out += (f". Closest miss: {_fmt_occ(cheapest['occ'])} ask ${cheapest['ask']:.2f} "
                f"bid ${cheapest['bid']:.2f} ({cheapest['spread_pct']:.0%} spread, "
                f"delta {cheapest.get('delta')}) — {cheapest['why']}")
    return out


# ═══════════════════ SWING SUBSYSTEM (v14) ═══════════════════
# Community-First Swing Execution Spec — strictly isolated from the day
# system: own channel, own counters, own P&L, own positions (list, up to 3).
SWING_CHANNEL      = "swing-trade-signals"
SWING_PREMIUM_MIN  = float(os.environ.get("SWING_PREMIUM_MIN", "0.75"))
SWING_PREMIUM_MAX  = float(os.environ.get("SWING_PREMIUM_MAX", "5.00"))
SWING_DTE_MIN      = int(os.environ.get("SWING_MIN_DTE", "30"))    # v14.14: from 30 days out
SWING_DTE_MAX      = int(os.environ.get("SWING_DTE_MAX", "365"))   # 12 months
SWING_MAX_PER_WEEK = int(os.environ.get("SWING_MAX_PER_WEEK", "2"))
SWING_MAX_ACTIVE   = int(os.environ.get("SWING_MAX_ACTIVE", "3"))
# v14.17 (Oct 27, Junior): losses were bigger than wins (PLTR -34%, JPM -18%
# vs wins of +1-2%). Tighter risk, faster exit on trades that never work,
# break-even lock at +10%. New env names so stale Render values can't override.
SWING_STOP_PCT     = float(os.environ.get("SWING_STOP_V2", "0.20"))       # 15-min candle-CLOSE stop
SWING_HARD_STOP    = float(os.environ.get("SWING_HARD_STOP_V2", "0.25"))  # resting GTC disaster stop
SWING_NOTWORK_PEAK = float(os.environ.get("SWING_NOTWORK_PEAK", "0.05"))  # never reached +5% ...
SWING_NOTWORK_LOSS = float(os.environ.get("SWING_NOTWORK_LOSS", "0.10"))  # ... and down 10% after day 1 -> out
SWING_TARGET_PCT   = 1.00          # +100% full exit
SWING_TRIM_AT      = 0.30          # +30% -> auto-sell 50%
SWING_MAX_OTM      = float(os.environ.get("SWING_OTM_CAP_PCT", "0.25"))   # v14.14: reach further OTM for affordable swings
# v14.14 (Oct 6, Junior): swings run in PAPER mode — watchlist to members
# (top 3 only, #daily-watchlist), simulated trades + management by DM only.
SWING_MODE         = os.environ.get("SWING_MODE", "paper").lower()          # paper | live
SWING_WATCHLIST_N  = int(os.environ.get("SWING_WATCHLIST_N", "3"))
SWING_LEARN_MIN_TRADES = int(os.environ.get("SWING_LEARN_MIN_TRADES", "20"))  # v14.18
SWING_WL_SCAN_MAX  = int(os.environ.get("SWING_WL_SCAN_MAX", "8"))   # v14.18: ranked names priced for the watchlist
SWING_MAX_SPREAD   = float(os.environ.get("SWING_SPREAD_MAX_MID", "0.07"))  # v14.16: 7% of mid

# step trail: peak threshold -> locked floor (software cancel-replace on GTC stop)
# v14.18: early rungs tightened (+10->+5, +15->+10, +20->+15). Paper winners were
# giving back nearly everything below +20% (NFLX +20%->+1.2%, AAPL +10%->+1.7%).
SWING_LADDER = [(0.10, 0.05), (0.15, 0.10), (0.20, 0.15), (0.30, 0.25),
                (0.40, 0.35), (0.50, 0.50), (0.60, 0.60), (0.70, 0.70),
                (0.80, 0.80), (0.90, 0.90)]
SWING_MILESTONES = [0.05, 0.10, 0.20, 0.30, 0.50, 0.70, 1.00]
# CPI 8:30 AM ET releases (48h swing-entry blackout windows precede these)
CPI_DATES = ["2026-09-11", "2026-10-14", "2026-11-10", "2026-12-10", "2027-01-13"]


def _swing_channel() -> str:
    return SWING_CHANNEL


def _iso_week_key() -> str:
    y, w, _ = datetime.now(ET).date().isocalendar()
    return f"{y}-W{w:02d}"


def _swing_positions() -> list:
    return list(load_state().get("swing_positions") or [])


def _swing_save_positions(plist: list):
    with _state_lock:
        s = load_state()
        s["swing_positions"] = plist
        _commit(s)


def _swing_week_count() -> int:
    s = load_state()
    wk = s.get("swing_week") or {}
    return int(wk.get(_iso_week_key()) or 0)


def _swing_bump_week_count():
    with _state_lock:
        s = load_state()
        wk = {k: v for k, v in (s.get("swing_week") or {}).items()
              if k == _iso_week_key()}          # keep only current week
        wk[_iso_week_key()] = int(wk.get(_iso_week_key()) or 0) + 1
        s["swing_week"] = wk
        _commit(s)


def _swing_entry_blackout_today() -> tuple[bool, str]:
    """Friday, pre-holiday Thursday, Fed shutdown days, and 48h pre-CPI —
    NO NEW swing entries. Managing existing positions stays allowed."""
    today = datetime.now(ET).date()
    if _no_trade_today():
        return True, "Fed/high-volatility shutdown day"
    if today.weekday() == 4:
        return True, "Friday — no new swings into the weekend"
    if today.weekday() == 3 and (today + timedelta(days=1)).isoformat() in {
            d.isoformat() for d in MARKET_HOLIDAYS}:
        return True, "pre-holiday Thursday"
    now = datetime.now(ET)
    for cd in CPI_DATES:
        try:
            cpi_dt = ET.localize(datetime.strptime(cd + " 08:30", "%Y-%m-%d %H:%M"))
        except Exception:
            continue
        if timedelta(0) <= (cpi_dt - now) <= timedelta(hours=48):
            return True, f"CPI release {cd} inside 48h"
    return False, ""


def _swing_earnings_within_48h(ticker: str) -> bool:
    """Per-ticker: earnings inside 48h rejects the SWING (day trade allowed)."""
    now = datetime.now(ET)
    for entry in _earnings_set | set(load_state().get("auto_earnings_blackout") or []):
        try:
            tk, ds = entry.split(":")
            if tk.strip().upper() != ticker.upper():
                continue
            edt = ET.localize(datetime.strptime(ds.strip() + " 16:00", "%Y-%m-%d %H:%M"))
            if timedelta(hours=-8) <= (edt - now) <= timedelta(days=SWING_EARNINGS_DAYS):
                return True
        except Exception:
            continue
    return False


_DAILY_CACHE: dict = {}


def _daily_bars(ticker: str, days: int = 40) -> list:
    """v14.12 FIX: Alpaca defaults `start` to the beginning of TODAY when it is
    omitted — the old call (limit only) returned <=1 daily bar, every ticker
    failed the 21-bar check and was skipped SILENTLY: no swing watchlist, no
    scans, no recap since launch. Now sends an explicit start date and caches
    for 4 minutes (completed daily bars don't change intraday)."""
    _today = datetime.now(ET).date()
    _key = (ticker, _today.isoformat(), days)
    _hit = _DAILY_CACHE.get(_key)
    if _hit and time_module.time() - _hit[0] < 240:
        return _hit[1]
    _start = (_today - timedelta(days=int(days * 1.6) + 10)).isoformat()
    bars = []
    for _feed in ("iex", "sip"):
        try:
            r = requests.get(f"https://data.alpaca.markets/v2/stocks/{ticker}/bars",
                             headers=_alpaca_headers(),
                             params={"timeframe": "1Day", "start": _start, "limit": 1000,
                                     "adjustment": "split", "feed": _feed},
                             timeout=8)
            bars = (r.json().get("bars") or []) if r.status_code == 200 else []
        except Exception:
            bars = []
        if len(bars) >= 21:
            break
    bars = bars[-days:]
    if bars:
        _DAILY_CACHE[_key] = (time_module.time(), bars)
    return bars


SWING_EARNINGS_DAYS = int(os.environ.get("SWING_EARNINGS_DAYS", "7"))


def _swing_levels(ticker: str) -> dict | None:
    """v14.12 swing setup engine (daily chart). Two setups, both TREND-FILTERED:
      BREAKOUT  — uptrend + price above the 20-day high (calls) / mirror (puts)
      PULLBACK  — uptrend + dipped to the 20 EMA in the last 2 sessions + now
                  back above yesterday's high (calls) / mirror for puts.
    Uptrend = price > 50 SMA, 20 SMA > 50 SMA, 20 SMA rising over 5 sessions."""
    bars = _daily_bars(ticker, 80)
    today = datetime.now(ET).date().isoformat()
    done = [b for b in bars if str(b.get("t", ""))[:10] < today]
    if len(done) < 50:
        return None
    px = _spot_price(ticker) or float(bars[-1]["c"])
    closes = [float(b["c"]) for b in done]
    sma20 = sum(closes[-20:]) / 20.0
    sma20_prev = sum(closes[-25:-5]) / 20.0
    sma50 = sum(closes[-50:]) / 50.0
    k = 2.0 / 21
    ema20 = sum(closes[:20]) / 20.0
    for c in closes[20:]:
        ema20 = c * k + ema20 * (1 - k)
    hi20 = max(float(b["h"]) for b in done[-20:])
    lo20 = min(float(b["l"]) for b in done[-20:])
    # v14.15 context for the journal: strength vs SPY, volume, daily range
    ret20 = (px - closes[-21]) / closes[-21] if len(closes) >= 21 else 0.0
    rs20 = None
    try:
        if ticker != "SPY":
            _sb = [b for b in _daily_bars("SPY", 80) if str(b.get("t", ""))[:10] < today]
            if len(_sb) >= 21:
                _spx = _spot_price("SPY") or float(_sb[-1]["c"])
                rs20 = round(ret20 - (_spx - float(_sb[-21]["c"])) / float(_sb[-21]["c"]), 4)
        else:
            rs20 = 0.0
    except Exception:
        rs20 = None
    try:
        _v20 = sum(float(b.get("v") or 0) for b in done[-20:]) / 20.0
        _vtd = float(bars[-1].get("v") or 0) if str(bars[-1].get("t", ""))[:10] >= today else float(done[-1].get("v") or 0)
        vol_ratio = round(_vtd / _v20, 2) if _v20 else None
    except Exception:
        vol_ratio = None
    try:
        _tr = [max(float(done[i]["h"]), float(done[i - 1]["c"])) - min(float(done[i]["l"]), float(done[i - 1]["c"]))
               for i in range(len(done) - 14, len(done))]
        atr_pct = round(sum(_tr) / 14.0 / px, 4)
    except Exception:
        atr_pct = None
    prev_h, prev_l = float(done[-1]["h"]), float(done[-1]["l"])
    low2 = min(float(done[-1]["l"]), float(done[-2]["l"]))
    high2 = max(float(done[-1]["h"]), float(done[-2]["h"]))
    up = px > sma50 and sma20 > sma50 and sma20 > sma20_prev
    dn = px < sma50 and sma20 < sma50 and sma20 < sma20_prev
    out = {"ticker": ticker, "px": round(px, 2), "trend": "up" if up else ("down" if dn else "none"),
           "hi20": round(hi20, 2), "lo20": round(lo20, 2), "ema20": round(ema20, 2),
           "sma50": round(sma50, 2), "strength": abs(sma20 - sma20_prev) / sma20_prev,
           "rs20": rs20, "ret20": round(ret20, 4), "vol_ratio": vol_ratio, "atr_pct": atr_pct,
           "trigger": None, "setup": None, "direction": None, "proximity": None, "plan": ""}
    if up:
        out["direction"] = "call"
        bo_lvl = hi20 * 1.001
        pulled = low2 <= ema20 * 1.01
        if px > bo_lvl:
            out.update(trigger=True, setup="BREAKOUT", proximity=0.0,
                       plan=f"broke above 20-day high ${hi20:.2f} in an uptrend")
        elif pulled and px > ema20 and px > prev_h:
            out.update(trigger=True, setup="PULLBACK", proximity=0.0,
                       plan=f"pulled back to the 20 EMA (${ema20:.2f}) and reclaimed yesterday's high ${prev_h:.2f}")
        else:
            d_bo = (bo_lvl - px) / px
            d_pb = ((prev_h - px) / px) if pulled else 9.9
            if d_pb <= d_bo:
                out.update(setup="PULLBACK", proximity=max(d_pb, 0.0),
                           plan=f"CALLS if it closes above ${prev_h:.2f} (pullback held the 20 EMA ${ema20:.2f})")
            else:
                out.update(setup="BREAKOUT", proximity=d_bo,
                           plan=f"CALLS on a break above ${bo_lvl:.2f} (20-day high)")
    elif dn:
        out["direction"] = "put"
        bd_lvl = lo20 * 0.999
        bounced = high2 >= ema20 * 0.99
        if px < bd_lvl:
            out.update(trigger=True, setup="BREAKDOWN", proximity=0.0,
                       plan=f"broke below 20-day low ${lo20:.2f} in a downtrend")
        elif bounced and px < ema20 and px < prev_l:
            out.update(trigger=True, setup="PULLBACK", proximity=0.0,
                       plan=f"bounced into the 20 EMA (${ema20:.2f}) and lost yesterday's low ${prev_l:.2f}")
        else:
            d_bd = (px - bd_lvl) / px
            d_pb = ((px - prev_l) / px) if bounced else 9.9
            if d_pb <= d_bd:
                out.update(setup="PULLBACK", proximity=max(d_pb, 0.0),
                           plan=f"PUTS if it closes below ${prev_l:.2f} (bounce rejected at the 20 EMA ${ema20:.2f})")
            else:
                out.update(setup="BREAKDOWN", proximity=d_bd,
                           plan=f"PUTS on a break below ${bd_lvl:.2f} (20-day low)")
    return out


def _swing_regime_ok(direction: str, spy: dict | None) -> bool:
    """Market filter: calls only when SPY is above its 50 SMA, puts only below."""
    if not spy:
        return True
    return (spy["px"] > spy["sma50"]) if direction == "call" else (spy["px"] < spy["sma50"])


def _swing_replace_bracket(pos: dict, new_floor: float) -> bool:
    """Cancel-replace the GTC bracket at a higher floor. Floor only rises."""
    occ, fill, qty = pos["occ_symbol"], pos["fill_price"], int(pos["qty"])
    if new_floor <= float(pos.get("floor") or 0):
        return True
    _clear_closing_orders(occ)
    target = _tick(fill * (1 + SWING_TARGET_PCT))
    oco_id, _ = place_oco_bracket(occ, fill, qty, trigger_override=_tick(new_floor),
                                  target_override=target, tif="GTC")
    if oco_id:
        pos["oco_id"] = oco_id
        pos["floor"] = _tick(new_floor)
        return True
    sid = place_stop_loss(occ, fill, qty, trigger_override=_tick(new_floor))
    pos["oco_id"] = None
    if sid:
        pos["floor"] = _tick(new_floor)
        return True
    send_emergency_dm(f"SWING {occ}: could not arm protection at ${new_floor:.2f}",
                      prefix="🚨 **TPP PROTECTION ALERT** 🚨")
    return False


def swing_monitor():
    """Per-tick management of all swing positions. Posts play-by-play to
    #profits-and-recaps; entries/exits/recaps to the swing channel."""
    plist = _swing_positions()
    if not plist:
        return
    now = datetime.now(ET)
    keep = []
    changed = False
    live_syms = None
    for pos in plist:
        occ, fill, qty = pos["occ_symbol"], float(pos["fill_price"]), int(pos["qty"])
        tkr = pos.get("ticker")
        # broker truth (survives restarts / manual closes)
        if time_module.time() - float(pos.get("entry_ts") or 0) > 120:
            if live_syms is None:
                try:
                    live_syms = {str(p.get("symbol", "")).replace(" ", "")
                                 for p in _tt_open_option_positions()}
                except Exception:
                    live_syms = None
            if live_syms is not None and occ.replace(" ", "") not in live_syms:
                real_px, _rq2 = _tt_actual_exit_fill(occ)
                bid_now = float((_live_option_quote(occ) or {}).get("bid") or 0)
                est = real_px or bid_now or float(pos.get("floor") or fill)
                pnl_p = (est - fill) / fill
                _tt_sweep_closing_orders(occ)
                post_to_discord(
                    SWING_CHANNEL,
                    f"{'✅' if pnl_p >= 0 else '❌'} **SWING {_fmt_occ(occ)} CLOSED** — "
                    f"broker fill detected\nEntry: ${fill:.2f} → Exit: ~${est:.2f} (est.)\n"
                    f"P&L: {pnl_p:+.1%} (${(est - fill) * 100 * qty:+.0f} est. on {qty})")
                post_to_discord("profits-and-recaps", f"🏁 **SWING {tkr} closed** ({pnl_p:+.1%}) — "
                                f"full recap in #swing-trade-signals.")
                changed = True
                continue
        q = _live_option_quote(occ)
        bid = float((q or {}).get("bid") or 0)
        if bid <= 0:
            keep.append(pos)
            continue
        pnl = (bid - fill) / fill
        pos["peak_pnl"] = max(float(pos.get("peak_pnl") or 0), pnl)
        pos["trough_pnl"] = min(float(pos.get("trough_pnl") or 0), pnl)
        peak = pos["peak_pnl"]

        # 15-min candle-close stop (SWING_STOP_PCT): evaluate only at candle boundaries
        cref = f"{now.hour}:{now.minute // 15}"
        if pos.get("candle_ref") != cref:
            pos["candle_ref"] = cref
            changed = True
            if pnl <= -SWING_STOP_PCT:
                exit_px = close_position_tt(occ, "SWING CANDLE-CLOSE STOP", bid, qty) or bid
                pnl_f = (exit_px - fill) / fill
                _tt_sweep_closing_orders(occ)
                post_to_discord(
                    SWING_CHANNEL,
                    f"🛑 **SWING {_fmt_occ(occ)} CLOSED** — 15-min candle closed below "
                    f"-{SWING_STOP_PCT:.0%}\nEntry: ${fill:.2f} → Exit: ${exit_px:.2f}\n"
                    f"P&L: {pnl_f:+.1%} (${(exit_px - fill) * 100 * qty:+.0f} on {qty}) — "
                    f"loss capped per the plan.")
                post_to_discord("profits-and-recaps", f"🏁 **SWING {tkr} closed** ({pnl_f:+.1%}) — "
                                f"full recap in #swing-trade-signals.")
                continue

        # v14.17 not-working exit: after day 1, never reached +5% and down 10%
        if (str(pos.get("entry_date") or "") < now.date().isoformat()
                and peak < SWING_NOTWORK_PEAK and pnl <= -SWING_NOTWORK_LOSS):
            exit_px = close_position_tt(occ, "SWING NOT-WORKING EXIT", bid, qty) or bid
            pnl_f = (exit_px - fill) / fill
            _tt_sweep_closing_orders(occ)
            post_to_discord(
                SWING_CHANNEL,
                f"🚪 **SWING {_fmt_occ(occ)} CLOSED** — trade never worked (never reached "
                f"+{SWING_NOTWORK_PEAK:.0%}), cut early instead of waiting for the full stop\n"
                f"Entry: ${fill:.2f} → Exit: ${exit_px:.2f}\n"
                f"P&L: {pnl_f:+.1%} (${(exit_px - fill) * 100 * qty:+.0f} on {qty}) — small loss, capital kept.")
            post_to_discord("profits-and-recaps", f"🏁 **SWING {tkr} closed** ({pnl_f:+.1%}) — "
                            f"full recap in #swing-trade-signals.")
            changed = True
            continue

        # recovery: dipped <=-15%, back to breakeven -> floor to -15%
        if (not pos.get("recovery") and pos["trough_pnl"] <= -0.15 and pnl >= 0
                and int(pos.get("stage") or 0) == 0):
            if _swing_replace_bracket(pos, fill * 0.85):
                pos["recovery"] = True
                post_to_discord("profits-and-recaps",
                                f"🔄 **SWING {_fmt_occ(occ)}** dipped {pos['trough_pnl']:+.1%} and "
                                f"fought back — floor raised to -15%.")
            changed = True

        # +30% trim: sell HALF, once (qty>=2)
        if not pos.get("trimmed") and peak >= SWING_TRIM_AT and qty >= 2:
            half = qty // 2
            exit_px = close_position_tt(occ, "SWING +30% TRIM", bid, half) or bid
            pos["qty"] = qty - half
            pos["trimmed"] = True
            changed = True
            _tt_sweep_closing_orders(occ)
            _swing_replace_bracket(pos, max(float(pos.get("floor") or 0), fill * 1.25))
            post_to_discord(
                "profits-and-recaps",
                f"✂️ **SWING TRIM — {_fmt_occ(occ)}**: +30% hit, **sold {half} of {qty} "
                f"({exit_px:+.2f}) to lock gains** (+${(exit_px - fill) * 100 * half:.0f} banked). "
                f"The remaining {pos['qty']} runs for +100% with the trail behind it.")
            qty = pos["qty"]
        elif not pos.get("trimmed") and peak >= SWING_TRIM_AT and qty == 1:
            pos["trimmed"] = True
            changed = True
            post_to_discord("profits-and-recaps",
                            f"✂️ SWING {_fmt_occ(occ)}: +30% trim skipped (1 contract can't be "
                            f"halved) — trail continues on the full position.")

        # step-trail ladder
        want = 0
        for k, (thr, lock) in enumerate(SWING_LADDER, start=1):
            if peak >= thr:
                want = k
        if want > int(pos.get("stage") or 0):
            thr, lock = SWING_LADDER[want - 1]
            if _swing_replace_bracket(pos, fill * (1 + lock)):
                pos["stage"] = want
                post_to_discord("profits-and-recaps",
                                f"🔔 **SWING {_fmt_occ(occ)}** peak {peak:+.1%} — floor stepped "
                                f"to {lock:+.0%} (stage {want}/{len(SWING_LADDER)}).")
            changed = True

        # milestone alerts (once each)
        hit = [m for m in SWING_MILESTONES if peak >= m and m not in (pos.get("milestones") or [])]
        for m in hit:
            pos.setdefault("milestones", []).append(m)
            changed = True
            post_to_discord("profits-and-recaps",
                            f"📈 **SWING {_fmt_occ(occ)}** crossed {m:+.0%} (now {pnl:+.1%}, "
                            f"floor ${float(pos.get('floor') or 0):.2f}). Taking profits early is "
                            f"always allowed — your gains are yours.")

        # 9:45 check-in / 3:45 pre-close
        today_s = now.date().isoformat()
        if now.hour == 9 and 45 <= now.minute <= 55 and pos.get("am_checkin") != today_s:
            pos["am_checkin"] = today_s
            changed = True
            post_to_discord("profits-and-recaps",
                            f"☀️ **SWING check-in — {_fmt_occ(occ)}**: {pnl:+.1%} "
                            f"(bid ${bid:.2f}), floor ${float(pos.get('floor') or 0):.2f}, "
                            f"{pos['qty']} contract(s){' (post-trim runner)' if pos.get('trimmed') else ''}.")
        if now.hour == 15 and 45 <= now.minute <= 55 and pos.get("pm_checkin") != today_s:
            pos["pm_checkin"] = today_s
            changed = True
            post_to_discord("profits-and-recaps",
                            f"🌙 **SWING pre-close — {_fmt_occ(occ)}**: {pnl:+.1%} "
                            f"(bid ${bid:.2f}), floor ${float(pos.get('floor') or 0):.2f} — "
                            f"holding overnight per plan (exp {pos.get('expiry')}).")
        keep.append(pos)
    if changed or len(keep) != len(plist):
        _swing_save_positions(keep)


def swing_watchlist_job():
    """v14.12: 3:00 PM swing watchlist — ALWAYS posts (members must see the
    hunt). Ranks trend-qualified tickers by distance to a trigger using cheap
    daily-bar math, then prices contracts for the top 3 only."""
    levels, fails = [], 0
    spy = None
    for tk in SWING_TICKERS:
        try:
            lv = _swing_levels(tk)
        except Exception as _e:
            log.warning(f"SWING levels {tk} failed: {_e}")
            lv = None
        if lv is None:
            fails += 1
            continue
        if tk == "SPY":
            spy = lv
        levels.append(lv)
    if spy is None:
        try:
            spy = _swing_levels("SPY")
        except Exception:
            spy = None
    bo, why = _swing_entry_blackout_today()
    hdr = (f"🧭 **Swing Watchlist** — the top {SWING_WATCHLIST_N} swing setups on our radar\n"
           + ("_Tracking only — not trade signals. Swing signals are paused while we test these setups._\n"
              if SWING_MODE == "paper" else "")
           + (f"🛑 **No new swings today** — {why}.\n" if bo else ""))
    if not levels:
        send_emergency_dm(f"SWING DATA FAILURE: daily bars unavailable for all {len(SWING_TICKERS)} "
                          f"swing tickers — the swing engine is blind today. Check Alpaca.",
                          prefix="🚨 **TPP SWING ALERT** 🚨")
        return
    cands = [lv for lv in levels if lv["trend"] != "none" and lv["proximity"] is not None
             and _swing_regime_ok(lv["direction"], spy)]
    cands.sort(key=lambda lv: (lv["proximity"], -lv["strength"]))
    lines = []
    # v14.18: price contracts while ranking — only names with a usable contract
    # (paper: $7 max, live: also the account budget) take a watchlist slot.
    _top, _picks = [], {}
    for lv in cands[:max(SWING_WL_SCAN_MAX, SWING_WATCHLIST_N)]:
        if len(_top) >= SWING_WATCHLIST_N:
            break
        _dg0 = {}
        try:
            _o0, _k0, _a0, _e0 = swing_select_contract(lv["ticker"], lv["direction"], _dg0,
                                                       enforce_budget=(SWING_MODE != "paper"))
        except Exception as _se:
            log.warning(f"SWING watchlist pricing {lv['ticker']} failed: {_se}")
            _o0 = None
        if _o0:
            _top.append(lv)
            _picks[lv["ticker"]] = (_o0, _a0, _dg0)
        else:
            log.info(f"SWING watchlist skip {lv['ticker']}: {_swing_diag_line(_dg0)}")
    with _state_lock:
        _wls = load_state()
        _wls["swing_wl"] = {"date": datetime.now(ET).date().isoformat(),
                            "tickers": [lv["ticker"] for lv in _top]}
        _commit(_wls)
    for lv in _top:
        tag = "🔥 TRIGGERED" if lv["trigger"] else f"{lv['proximity']:.1%} from trigger"
        lines.append(f"**{lv['ticker']}** ${lv['px']:.2f} — {lv['trend'].upper()}TREND · "
                     f"{lv['setup']} ({tag})\n  {lv['plan']}")
    if not lines and cands:
        body = (f"{len(cands)} swing setup(s) lined up with the trend today, but none had a "
                f"contract inside our rules (max ${SWING_HARD_MAX:.2f}, liquid, right delta). "
                f"We don't force it.")
    elif not lines:
        trend_n = sum(1 for lv in levels if lv["trend"] != "none")
        body = (f"No clean swing setups today — {trend_n}/{len(levels)} tickers trending, none "
                f"lined up with the market direction (SPY "
                + (("above" if spy and spy["px"] > spy["sma50"] else "below") if spy else "n/a")
                + " its 50-day). We only swing with the trend.")
    else:
        body = "\n".join(lines)
    post_to_discord("daily-watchlist", hdr + body)
    # v14.14: private contract report — what we'd buy for each, or exactly why not
    try:
        _rep = []
        for lv in _top:
            _o, _a, _dg = _picks.get(lv["ticker"], (None, None, {}))
            if _o:
                _pk = _dg.get("pick") or {}
                _rep.append(f"**{lv['ticker']} {lv['direction'].upper()}** → {_fmt_occ(_o)} ask ${_a:.2f} "
                            f"(bid ${_pk.get('bid', 0):.2f}, {_pk.get('spread_pct', 0):.0%} spread, "
                            f"delta {_pk.get('delta')}, {_pk.get('dte')} DTE)")
            else:
                _rep.append(f"**{lv['ticker']} {lv['direction'].upper()}** → none. {_swing_diag_line(_dg)}")
        if _rep:
            send_emergency_dm("Watchlist contracts (what the paper test would buy):\n" + "\n".join(_rep),
                              prefix="🧪 **SWING PAPER TEST** (no real orders)")
    except Exception as _re:
        log.warning(f"swing contract report failed: {_re}")
    if fails:
        log.warning(f"SWING watchlist: {fails} ticker(s) had no daily data")
    log.info("JOB: swing watchlist posted")


# ═══════════════════ TRADE JOURNAL + WEEKLY REPORT (v14.15) ═══════════════════
# Every closed trade — live day trades, shadow (paper-only day setups) and swing
# paper trades — is written to ONE journal with the setup, the conditions at
# entry, how it played out, and WHY it won or lost (rules below). The journal
# survives the daily reset (PERSIST_KEYS) AND restarts: each entry is also
# saved to Discord (DISCORD_CHANNEL_JOURNAL if set, else Junior's DM) with a
# compact data footer, and rebuilt from there at boot.
# Friday after the close: a weekly report DM — every trade with its why, the
# record per setup, what the winners had in common, and a KEEP / ADJUST /
# NEED MORE TRADES verdict per setup — plus the full journal as a CSV file.
_JRNL_TAG = "JRNL:"
JOURNAL_MAX = 800
SETUP_GATE = os.environ.get("SETUP_GATE", "1") == "1"
SETUP_GATE_MIN_N = int(os.environ.get("SETUP_GATE_MIN_N", "10"))
SETUP_KEEP_WIN = float(os.environ.get("SETUP_KEEP_WIN", "0.55"))
SETUP_FAIL_WIN = float(os.environ.get("SETUP_FAIL_WIN", "0.45"))
_KIND_LABEL = {"day": "LIVE DAY", "shadow": "SHADOW DAY", "swing_paper": "SWING PAPER",
               "swing": "LIVE SWING"}
_journal_chan_cache: dict = {}
JOURNAL_DAY = os.environ.get("JOURNAL_DAY", "1") == "1"   # v14.22: day trades journaled too


def _journal_channel() -> str | None:
    cid = os.environ.get("DISCORD_CHANNEL_JOURNAL", "").strip()
    if cid:
        return cid
    if _journal_chan_cache.get("dm"):
        return _journal_chan_cache["dm"]
    if not JUNIOR_USER_IDS:
        return None
    try:
        r = requests.post(f"{DISCORD_API}/users/@me/channels",
                          headers={"Authorization": f"Bot {DISCORD_BOT_TOKEN}",
                                   "Content-Type": "application/json"},
                          json={"recipient_id": JUNIOR_USER_IDS[0]}, timeout=10)
        if r.status_code in (200, 201):
            _journal_chan_cache["dm"] = r.json()["id"]
            return _journal_chan_cache["dm"]
    except Exception as e:
        log.warning(f"journal channel lookup failed: {e}")
    return None


def _journal() -> list:
    return list(load_state().get("journal") or [])


def _pct(x, d=1):
    return "n/a" if x is None else f"{x * 100:+.{d}f}%"


def _journal_why(r: dict) -> tuple:
    """Rules-based explanation of a result. Returns (cause_code, [reasons]).
    cause codes: WIN_CLEAN, WIN_DIP, WIN_TRAIL, WIN_TARGET,
                 GAVE_BACK, CONTRACT, FAILED_FAST, NO_FOLLOW, WRONG_WAY"""
    k = r.get("kind")
    pct = float(r.get("pct") or 0)
    peak = float(r.get("peak") or 0)
    trough = float(r.get("trough") or 0)
    fav = r.get("stock_fav")
    why_exit = str(r.get("exit_reason") or "").lower()
    c = r.get("ctx") or {}
    out = []
    if pct > 0:
        if "target" in why_exit or "+100%" in why_exit:
            code = "WIN_TARGET"; out.append("ran all the way to the profit target")
        elif any(w in why_exit for w in ("trail", "floor", "lock")):
            code = "WIN_TRAIL"; out.append(f"ran to {_pct(peak, 0)} and the trailing stop locked in profit")
        elif trough <= -0.10:
            code = "WIN_DIP"; out.append(f"dipped to {_pct(trough, 0)} first, then worked")
        else:
            code = "WIN_CLEAN"; out.append("worked right away (never went meaningfully red)")
    else:
        mins = r.get("mins")
        days = r.get("days")
        fast = (mins is not None and mins <= 15) or (k == "swing_paper" and days is not None and days <= 1)
        if peak >= 0.10:
            code = "GAVE_BACK"
            out.append(f"was up {_pct(peak, 0)} then reversed into a loss — the exit gave it all back")
        elif fav is not None and fav > 0.003 and k != "shadow":
            code = "CONTRACT"
            out.append(f"the stock moved OUR way ({_pct(fav)}) but the option still lost — "
                       f"contract choice (delta {c.get('delta', 'n/a')}) / time decay")
        elif fast and peak < 0.03:
            code = "FAILED_FAST"
            out.append("reversed right after entry — fake-out or late entry")
        elif any(w in why_exit for w in ("chop", "flatten", "time exit", "eod", "window")) or abs(pct) < 0.06:
            code = "NO_FOLLOW"
            out.append("no follow-through — the stock went nowhere")
        else:
            code = "WRONG_WAY"
            out.append("the stock moved against the setup" + (f" ({_pct(fav)})" if fav is not None else ""))
        stop_lvl = -_stop_pct() if k == "day" else None
        if stop_lvl is not None and pct < stop_lvl - 0.05:
            out.append(f"stop filled late ({_pct(pct)} vs {_pct(stop_lvl, 0)} plan) — slippage")
    # contributing conditions (same checks for wins and losses so the report
    # can compare them)
    if c.get("with_spy") is False:
        out.append("traded AGAINST the market (SPY going the other way)")
    ch = c.get("vwap_dist")
    if ch is not None and abs(ch) > 0.003:
        out.append(f"entered {_pct(abs(ch), 2)} away from VWAP (chasing)")
    vr = c.get("vol_ratio")
    if vr is not None and vr < 0.8:
        out.append(f"light volume ({vr:.1f}x normal)")
    rs = c.get("rs20")
    if rs is not None and k in ("swing_paper", "swing"):
        if (rs < 0 and r.get("dir") == "call") or (rs > 0 and r.get("dir") == "put"):
            out.append("stock was WEAKER than SPY for the trade direction")
    dl = c.get("delta")
    if dl is not None and dl < 0.30:
        out.append(f"low-delta contract ({dl:.2f}) — barely moves with the stock")
    return code, out


_FIX = {"GAVE_BACK": "lock profits sooner (tighter trail / take half earlier)",
        "CONTRACT": "use a closer-to-the-money contract (higher delta, more time)",
        "FAILED_FAST": "wait for a confirmation candle — stop chasing the first move",
        "NO_FOLLOW": "only take it with strong volume / a clear trend day",
        "WRONG_WAY": "add a filter (see the condition checks below) so it only fires in its best conditions"}


def journal_add(rec: dict, flush: bool = True):
    """Add one closed trade. Never raises."""
    try:
        with _state_lock:
            s = load_state()
            seq = int(s.get("journal_seq") or 0) + 1
            s["journal_seq"] = seq
            rec = dict(rec)
            rec.setdefault("closed", datetime.now(ET).date().isoformat())
            rec["id"] = f"{rec.get('kind', 'x')[:2]}{datetime.now(ET).strftime('%y%m%d%H%M%S')}{seq % 1000:03d}"
            code, why = _journal_why(rec)
            rec["cause"] = code
            rec["why"] = why
            rec["win"] = float(rec.get("pct") or 0) > 0
            rec["_p"] = False
            jl = (s.get("journal") or []) + [rec]
            s["journal"] = jl[-JOURNAL_MAX:]
            _commit(s)
        log.info(f"JOURNAL +{rec.get('kind')} {rec.get('ticker')} {rec.get('setup')} "
                 f"{_pct(rec.get('pct'))} [{code}]")
        if flush:
            _journal_flush()
    except Exception as e:
        log.warning(f"journal_add failed: {e}")


def _journal_line(r: dict) -> str:
    return (f"{'✅' if r.get('win') else '❌'} {_KIND_LABEL.get(r.get('kind'), r.get('kind'))} · "
            f"**{r.get('ticker')} {str(r.get('dir') or '').upper()}** {r.get('setup')} "
            f"{_pct(r.get('pct'))} (peak {_pct(r.get('peak'), 0)}) — {(r.get('why') or [''])[0]}")


def _journal_flush():
    """Save unsaved journal entries to Discord (human line + data footer)."""
    import base64, zlib
    jl = _journal()
    todo = [r for r in jl if not r.get("_p")]
    if not todo:
        return
    cid = _journal_channel()
    if not cid:
        return
    hdr = {"Authorization": f"Bot {DISCORD_BOT_TOKEN}", "Content-Type": "application/json"}
    done_ids = set()
    i = 0
    while i < len(todo):
        n = min(6, len(todo) - i)
        while n >= 1:
            chunk = todo[i:i + n]
            slim = [{k: v for k, v in r.items() if k != "_p"} for r in chunk]
            enc = base64.b64encode(zlib.compress(json.dumps(slim, separators=(",", ":"),
                                                            default=str).encode(), 9)).decode()
            text = "📓 **Trade journal**\n" + "\n".join(_journal_line(r)[:220] for r in chunk)
            body = text + "\n-# " + _JRNL_TAG + enc
            if len(body) <= 1990 or n == 1:
                break
            n -= 1
        if len(body) > 1990:          # single oversized entry: drop the long text fields
            r0 = dict(slim[0]); r0.pop("plan", None); r0["why"] = (r0.get("why") or [])[:2]
            enc = base64.b64encode(zlib.compress(json.dumps([r0], separators=(",", ":"),
                                                            default=str).encode(), 9)).decode()
            body = "📓 **Trade journal**\n" + _journal_line(chunk[0])[:200] + "\n-# " + _JRNL_TAG + enc
        try:
            rr = requests.post(f"{DISCORD_API}/channels/{cid}/messages", headers=hdr,
                               json={"content": body[:2000]}, timeout=10)
            if rr.status_code in (200, 201):
                done_ids.update(r["id"] for r in chunk)
            else:
                log.warning(f"journal save failed {rr.status_code}: {rr.text[:150]}")
                break
        except Exception as e:
            log.warning(f"journal save failed: {e}")
            break
        i += n
    if done_ids:
        with _state_lock:
            s = load_state()
            for r in s.get("journal") or []:
                if r.get("id") in done_ids:
                    r["_p"] = True
            _commit(s)


def _journal_resync():
    """Boot: rebuild the journal from the saved Discord messages (newest 1,000)."""
    import base64, zlib
    cid = _journal_channel()
    if not cid:
        return
    hdr = {"Authorization": f"Bot {DISCORD_BOT_TOKEN}"}
    have = {r.get("id") for r in _journal()}
    found, before = [], None
    try:
        for _page in range(10):
            params = {"limit": 100}
            if before:
                params["before"] = before
            r = requests.get(f"{DISCORD_API}/channels/{cid}/messages", headers=hdr,
                             params=params, timeout=10)
            if r.status_code != 200:
                break
            msgs = r.json()
            if not msgs:
                break
            for m in msgs:
                c = m.get("content") or ""
                if _JRNL_TAG in c:
                    try:
                        enc = c.split(_JRNL_TAG, 1)[1].strip().split()[0]
                        for rec in json.loads(zlib.decompress(base64.b64decode(enc)).decode()):
                            if rec.get("id") and rec["id"] not in have:
                                rec["_p"] = True
                                found.append(rec)
                                have.add(rec["id"])
                    except Exception:
                        continue
            before = msgs[-1]["id"]
            if len(msgs) < 100:
                break
    except Exception as e:
        log.warning(f"journal resync failed: {e}")
    if found:
        with _state_lock:
            s = load_state()
            jl = (s.get("journal") or []) + found
            jl.sort(key=lambda x: (str(x.get("closed") or ""), str(x.get("id") or "")))
            s["journal"] = jl[-JOURNAL_MAX:]
            _commit(s)
    log.info(f"JOURNAL restored: {len(found)} entries from Discord ({len(_journal())} total)")


def _setup_stats(rows: list) -> dict:
    n = len(rows)
    w = sum(1 for r in rows if r.get("win"))
    avg = sum(float(r.get("pct") or 0) for r in rows) / n if n else 0.0
    usd = sum(float(r.get("usd") or 0) for r in rows if r.get("usd") is not None)
    return {"n": n, "w": w, "l": n - w, "win": (w / n) if n else None, "avg": avg, "usd": usd}


def _setup_verdict(kind: str, st: dict, rows: list) -> str:
    if st["n"] < 5:
        return f"⏳ NEED MORE TRADES ({st['n']} so far — judging at 5+, going live needs {SETUP_GATE_MIN_N}+)"
    if st["win"] >= SETUP_KEEP_WIN and st["avg"] > 0:
        if kind in ("shadow", "swing_paper") and st["n"] >= SETUP_GATE_MIN_N:
            return "✅ KEEP — proven on paper. READY TO GO LIVE (your call)"
        return "✅ KEEP — replicate it"
    causes = {}
    for r in rows:
        if not r.get("win"):
            causes[r.get("cause")] = causes.get(r.get("cause"), 0) + 1
    top = max(causes, key=causes.get) if causes else None
    return f"🔧 ADJUST — main loss cause: {top or 'n/a'} → {_FIX.get(top, 'review the trades')}"


def _condition_checks(rows: list) -> list:
    """Compare win rates when a condition was true vs false (needs 2+ each)."""
    tests = {
        "with SPY (market same direction)": lambda r: (r.get("ctx") or {}).get("with_spy"),
        "stock stronger than SPY": lambda r: (None if (r.get("ctx") or {}).get("rs20") is None else
                                              (((r.get("ctx") or {})["rs20"] > 0) == (r.get("dir") == "call"))),
        "volume above normal": lambda r: (None if (r.get("ctx") or {}).get("vol_ratio") is None else
                                          (r.get("ctx") or {})["vol_ratio"] >= 1.0),
        "entry near VWAP (<0.3%)": lambda r: (None if (r.get("ctx") or {}).get("vwap_dist") is None else
                                              abs((r.get("ctx") or {})["vwap_dist"]) <= 0.003),
        "before 10:30 AM": lambda r: (None if not (r.get("ctx") or {}).get("hhmm") else
                                      str((r.get("ctx") or {})["hhmm"]) < "10:30"),
        "contract delta 0.40+": lambda r: (None if (r.get("ctx") or {}).get("delta") is None else
                                           (r.get("ctx") or {})["delta"] >= 0.40),
    }
    out = []
    for name, f in tests.items():
        yes, no = [], []
        for r in rows:
            try:
                v = f(r)
            except Exception:
                v = None
            if v is True:
                yes.append(r)
            elif v is False:
                no.append(r)
        if len(yes) >= 2 and len(no) >= 2:
            wy = sum(1 for r in yes if r.get("win")) / len(yes)
            wn = sum(1 for r in no if r.get("win")) / len(no)
            if abs(wy - wn) >= 0.20:
                better = "WITH" if wy > wn else "WITHOUT"
                out.append(f"wins more {better} '{name}': {wy:.0%} of {len(yes)} vs {wn:.0%} of {len(no)}")
    return out


def swing_setup_proven(setup: str) -> tuple:
    """v14.15 SWING GO-LIVE RULE: a swing setup may place REAL trades only
    after its paper record proves it — SETUP_GATE_MIN_N+ closed paper trades,
    win rate >= SETUP_KEEP_WIN and a positive average (last 20). Losing or
    unproven setups stay paper-only and keep being scored."""
    if not SETUP_GATE:
        return True, ""
    rows = [r for r in _journal() if r.get("kind") == "swing_paper" and r.get("setup") == setup][-20:]
    st = _setup_stats(rows)
    if st["n"] >= SETUP_GATE_MIN_N and st["win"] >= SETUP_KEEP_WIN and st["avg"] > 0:
        return True, ""
    return False, (f"{setup} not proven on paper yet ({st['w']}W/{st['l']}L of {st['n']}; "
                   f"needs {SETUP_GATE_MIN_N}+ trades, {SETUP_KEEP_WIN:.0%}+ wins, positive average)")


def setup_gate_ok(kind: str, setup: str) -> tuple:
    """Only setups that are NOT failing trade live. A live setup is paused once
    it has SETUP_GATE_MIN_N+ journaled trades with win rate < SETUP_FAIL_WIN
    and a negative average (last 20 trades). Returns (ok, why)."""
    if not SETUP_GATE or not setup:
        return True, ""
    rows = [r for r in _journal() if r.get("kind") == kind and r.get("setup") == setup][-20:]
    st = _setup_stats(rows)
    if st["n"] >= SETUP_GATE_MIN_N and st["win"] < SETUP_FAIL_WIN and st["avg"] < 0:
        return False, (f"{setup} is paused by the setup gate — last {st['n']} trades "
                       f"{st['w']}W/{st['l']}L ({st['win']:.0%}), avg {_pct(st['avg'])}")
    return True, ""


def _journal_csv(rows: list) -> bytes:
    import csv, io
    cols = ["closed", "kind", "ticker", "dir", "setup", "result", "pct", "peak", "trough", "usd",
            "entry", "exit", "exit_reason", "cause", "why", "stock_fav", "mins", "days",
            "with_spy", "vwap_dist", "vol_ratio", "rs20", "delta", "dte", "hhmm", "occ", "plan"]
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(cols)
    for r in rows:
        c = r.get("ctx") or {}
        w.writerow([r.get("closed"), r.get("kind"), r.get("ticker"), r.get("dir"), r.get("setup"),
                    "WIN" if r.get("win") else "LOSS", r.get("pct"), r.get("peak"), r.get("trough"),
                    r.get("usd"), r.get("entry"), r.get("exit"), r.get("exit_reason"), r.get("cause"),
                    " | ".join(r.get("why") or []), r.get("stock_fav"), r.get("mins"), r.get("days"),
                    c.get("with_spy"), c.get("vwap_dist"), c.get("vol_ratio"), c.get("rs20"),
                    c.get("delta"), c.get("dte"), c.get("hhmm"), r.get("occ"), r.get("plan")])
    return buf.getvalue().encode()


def _dm_send_chunks(text: str, prefix: str):
    """Split a long report into <=1900-char DMs on line boundaries."""
    parts, cur = [], ""
    for line in text.split("\n"):
        if len(cur) + len(line) + 1 > 1800:
            parts.append(cur)
            cur = ""
        cur += line + "\n"
    if cur.strip():
        parts.append(cur)
    for i, p in enumerate(parts):
        send_emergency_dm(p.rstrip(), prefix=prefix if i == 0 else "📒 (cont.)")


def _dm_upload(filename: str, data: bytes, content: str):
    hdr = {"Authorization": f"Bot {DISCORD_BOT_TOKEN}"}
    for uid in JUNIOR_USER_IDS:
        try:
            dm = requests.post(f"{DISCORD_API}/users/@me/channels",
                               headers=dict(hdr, **{"Content-Type": "application/json"}),
                               json={"recipient_id": uid}, timeout=10)
            if dm.status_code not in (200, 201):
                continue
            requests.post(f"{DISCORD_API}/channels/{dm.json()['id']}/messages", headers=hdr,
                          data={"payload_json": json.dumps({"content": content})},
                          files={"files[0]": (filename, data, "text/csv")}, timeout=20)
        except Exception as e:
            log.warning(f"report upload failed: {e}")


def weekly_report(send: bool = True, week: str | None = None) -> str:
    """Friday report: every trade this week with why it won/lost, the record
    per setup (this week + all time), conditions that separate winners from
    losers, and a verdict per setup."""
    jl = _journal()
    today = datetime.now(ET).date()
    wk = week or f"{today.isocalendar()[0]}-W{today.isocalendar()[1]:02d}"

    def _wk(r):
        try:
            d = date.fromisoformat(str(r.get("closed"))[:10])
            return f"{d.isocalendar()[0]}-W{d.isocalendar()[1]:02d}"
        except Exception:
            return ""
    this = [r for r in jl if _wk(r) == wk]
    if not JOURNAL_DAY:
        jl = [r for r in jl if r.get("kind") in ("swing_paper", "swing")]
        this = [r for r in this if r.get("kind") in ("swing_paper", "swing")]
    L = [f"📒 **WEEKLY SWING REPORT — {wk}**",
         f"{len(this)} trades closed this week · {len(jl)} in the journal all-time", ""]
    for kind in ("day", "shadow", "swing_paper", "swing"):
        all_k = [r for r in jl if r.get("kind") == kind]
        wk_k = [r for r in this if r.get("kind") == kind]
        if not all_k:
            continue
        L.append(f"__**{_KIND_LABEL[kind]}**__")
        for setup in sorted({r.get("setup") for r in all_k}, key=str):
            rows_all = [r for r in all_k if r.get("setup") == setup]
            rows_wk = [r for r in wk_k if r.get("setup") == setup]
            sa, sw = _setup_stats(rows_all), _setup_stats(rows_wk)
            L.append(f"**{setup}** — week {sw['w']}W/{sw['l']}L"
                     + (f" ({sw['win']:.0%}, avg {_pct(sw['avg'])})" if sw["n"] else "")
                     + f" · all-time {sa['w']}W/{sa['l']}L"
                     + (f" ({sa['win']:.0%}, avg {_pct(sa['avg'])})" if sa["n"] else "")
                     + (f" · ${sa['usd']:+.0f}" if kind == "day" and sa["usd"] else ""))
            L.append("  → " + _setup_verdict(kind, sa, rows_all))
            wins = [r for r in rows_all if r.get("win")]
            if wins:
                wc = {}
                for r in wins:
                    wc[r.get("cause")] = wc.get(r.get("cause"), 0) + 1
                L.append("  winners: " + ", ".join(f"{k} ×{v}" for k, v in sorted(wc.items(), key=lambda x: -x[1])))
            for cc in _condition_checks(rows_all):
                L.append("  🔎 " + cc)
        L.append("")
    if this:
        L.append("__**Every trade this week**__")
        for r in this:
            L.append(f"{'✅' if r.get('win') else '❌'} {str(r.get('closed'))[5:]} "
                     f"{_KIND_LABEL.get(r.get('kind'), '')} {r.get('ticker')} {str(r.get('dir') or '').upper()} "
                     f"{r.get('setup')} {_pct(r.get('pct'))} (peak {_pct(r.get('peak'), 0)})"
                     + (f" ${float(r['usd']):+.0f}" if r.get("usd") is not None else ""))
            for y in (r.get("why") or [])[:3]:
                L.append(f"   · {y}")
    else:
        L.append("No trades closed this week.")
    text = "\n".join(L)
    # short coach summary from Claude (optional, never blocks the report)
    coach = ""
    if this:
        try:
            _brief = json.dumps([{k: r.get(k) for k in ("kind", "ticker", "dir", "setup", "pct", "peak",
                                                         "cause", "why", "ctx")} for r in this][-60:],
                                default=str)[:12000]
            _cl = anthropic_sdk.Anthropic(api_key=ANTHROPIC_API_KEY, timeout=60.0, max_retries=1)
            _rp = _cl.messages.create(
                model=CLAUDE_MODEL, max_tokens=500,
                messages=[{"role": "user", "content":
                           "You are reviewing one week of an options trading bot's SWING trade journal (paper test before going live). In plain English "
                           "for a beginner, under 900 characters: (1) which setups worked and the conditions "
                           "they shared, (2) which lost and the single most likely fix for each. Only use the "
                           "data below; if the sample is too small to conclude, say so. No hype.\n" + _brief}])
            coach = _rp.content[0].text.strip()
        except Exception as e:
            log.warning(f"weekly coach summary failed: {e}")
    if coach:
        text += "\n\n🧠 **Coach summary**\n" + coach[:1500]
    if send:
        _dm_send_chunks(text, prefix="📒 **TPP WEEKLY SWING REPORT**")
        try:
            _dm_upload(f"tpp_swing_journal_{wk}.csv", _journal_csv(jl),
                       f"📎 Full swing journal ({len(jl)} trades) — open in Excel/Google Sheets.")
        except Exception as e:
            log.warning(f"journal csv failed: {e}")
    return text


def _day_entry_ctx(ticker: str, direction: str, occ: str | None) -> dict:
    """Conditions at a day-trade entry, for the journal."""
    c = {"hhmm": datetime.now(ET).strftime("%H:%M")}
    try:
        st = _mkt_structure.get(ticker) or {}
        cs = [x for x in (st.get("candles") or []) if x.get("close") is not None]
        if cs:
            px = float(cs[-1]["close"])
            c["px"] = px
            vw = st.get("vwap")
            if vw:
                c["vwap_dist"] = round((px - float(vw)) / float(vw), 4)
            vols = [float(x.get("volume") or 0) for x in cs[-21:-1]]
            if vols and sum(vols) > 0:
                c["vol_ratio"] = round(float(cs[-1].get("volume") or 0) / (sum(vols) / len(vols)), 2)
        sp = _mkt_structure.get("SPY") or {}
        scs = [x for x in (sp.get("candles") or []) if x.get("close") is not None]
        if scs and sp.get("vwap"):
            spy_up = float(scs[-1]["close"]) > float(sp["vwap"])
            c["with_spy"] = spy_up if direction == "call" else (not spy_up)
        if occ:
            k = int(occ.replace(" ", "")[-8:]) / 1000.0
            if c.get("px"):
                c["itm"] = round(((c["px"] - k) if direction == "call" else (k - c["px"])) / c["px"], 4)
    except Exception as e:
        log.warning(f"entry ctx {ticker}: {e}")
    return c


_LAST_CLEARED: dict = {}


def _journal_day_close(pos: dict | None, ticker, direction, pnl_pct, pnl_dollar, exit_reason):
    if not JOURNAL_DAY:
        return
    try:
        pos = pos or {}
        ctx = dict(pos.get("ctx") or {})
        mins, fav = None, None
        try:
            et = datetime.fromisoformat(pos.get("entry_time"))
            mins = round((datetime.now(ET) - et).total_seconds() / 60, 1)
        except Exception:
            pass
        try:
            st = _mkt_structure.get(ticker) or {}
            cs = [x for x in (st.get("candles") or []) if x.get("close") is not None]
            if cs and ctx.get("px"):
                fav = (float(cs[-1]["close"]) - ctx["px"]) / ctx["px"] * (1 if direction == "call" else -1)
        except Exception:
            pass
        journal_add({"kind": "day", "ticker": ticker, "dir": direction,
                     "setup": pos.get("setup") or "AI_DECISION", "occ": pos.get("occ_symbol"),
                     "entry": pos.get("fill_price"), "pct": round(float(pnl_pct or 0), 4),
                     "usd": None if pnl_dollar is None else round(float(pnl_dollar), 2),
                     "peak": round(float(pos.get("peak_pnl") or 0), 4),
                     "trough": round(float(pos.get("trough_pnl") or 0), 4),
                     "exit_reason": exit_reason or "", "mins": mins,
                     "stock_fav": None if fav is None else round(fav, 4),
                     "plan": str(pos.get("setup_desc") or "")[:200], "ctx": ctx})
    except Exception as e:
        log.warning(f"journal (day) failed: {e}")


# ═══════════════════ SWING PAPER ENGINE (v14.14) ═══════════════════
# Simulated swings: real setups, real contracts, real quotes — NO orders.
# Fill = ask at entry, exits at the bid, managed with the exact live swing
# rules (-40% disaster, -30% on 15-min closes, recovery -15%, trim half at
# +30%, 10-rung step trail, +100% target). Everything reports to Junior by DM.
# The book rides along in a tiny footer on each paper DM so a redeploy can
# rebuild it (Render wipes /tmp on every restart).
_PAPER_TAG = "PAPERBOOK:"


def _paper_book() -> dict:
    b = load_state().get("swing_paper") or {}
    b.setdefault("open", [])
    b.setdefault("closed", [])
    b.setdefault("week", {})
    b.setdefault("stats", {"n": 0, "w": 0, "l": 0, "sum_pct": 0.0, "skips": 0})
    return b


def _paper_save(b: dict):
    with _state_lock:
        st = load_state()
        st["swing_paper"] = b
        _commit(st)


def _paper_footer(b: dict) -> str:
    import base64, zlib
    slim = {"open": b.get("open", []), "closed": (b.get("closed") or [])[-6:],
            "week": {k: v for k, v in (b.get("week") or {}).items() if k == _iso_week_key()},
            "stats": b.get("stats")}
    raw = json.dumps(slim, separators=(",", ":"), default=str).encode()
    return "\n-# " + _PAPER_TAG + base64.b64encode(zlib.compress(raw, 9)).decode()


def _paper_dm(msg: str, b: dict | None = None):
    body = msg[:1350]
    if b is not None:
        foot = _paper_footer(b)
        if len(body) + len(foot) < 1900:
            body += foot
    send_emergency_dm(body, prefix="🧪 **SWING PAPER TEST** (no real orders)")


def _paper_resync_from_dm():
    """Boot: rebuild the paper book from the newest PAPERBOOK footer in the DM."""
    import base64, zlib
    if load_state().get("swing_paper") or not JUNIOR_USER_IDS:
        return
    try:
        hdr = {"Authorization": f"Bot {DISCORD_BOT_TOKEN}", "Content-Type": "application/json"}
        dm = requests.post(f"{DISCORD_API}/users/@me/channels", headers=hdr,
                           json={"recipient_id": JUNIOR_USER_IDS[0]}, timeout=10)
        if dm.status_code not in (200, 201):
            return
        r = requests.get(f"{DISCORD_API}/channels/{dm.json()['id']}/messages",
                         headers=hdr, params={"limit": 100}, timeout=10)
        if r.status_code != 200:
            return
        for m in r.json():                       # newest first
            c = m.get("content") or ""
            if _PAPER_TAG in c:
                enc = c.split(_PAPER_TAG, 1)[1].strip().split()[0]
                b = json.loads(zlib.decompress(base64.b64decode(enc)).decode())
                b.setdefault("open", []); b.setdefault("closed", [])
                b.setdefault("week", {}); b.setdefault("stats", {"n": 0, "w": 0, "l": 0, "sum_pct": 0.0, "skips": 0})
                _paper_save(b)
                log.info(f"PAPER book restored from DM: {len(b['open'])} open, {b['stats'].get('n')} closed")
                return
    except Exception as e:
        log.warning(f"paper resync failed: {e}")


# ═══════ v14.17 SWING LEARNING LOOP (Oct 27, Junior) ═══════
# Winners -> find setups that look like them. Losers -> find what went wrong,
# turn it into a filter, apply it to the very next trade. Rules-based and
# visible: every skip and every lesson is DM'd with the numbers behind it.
SWING_LEARN = os.environ.get("SWING_LEARN", "1") == "1"
SWING_LEARN_MIN_EACH = int(os.environ.get("SWING_LEARN_MIN_EACH", "2"))  # trades per side before a filter can switch on
SWING_LEARN_MAX_FILTERS = int(os.environ.get("SWING_LEARN_MAX_FILTERS", "2"))  # never strangle the hunt

_COND_LABEL = {
    "rs_aligned":   "stock stronger than SPY in the trade's direction",
    "vol_up":       "volume at or above normal",
    "delta_40":     "contract delta 0.40+ (moves with the stock)",
    "not_extended": "entry within 3% of the 20 EMA (not chasing)",
    "strong_trend": "strong trend (20 SMA up/down 1%+ in 5 days)",
    "calm_range":   "normal daily range (ATR under 3%)",
}


def _swing_conditions(lv: dict, pk: dict, direction: str) -> dict:
    """True/False/None per condition for a candidate (or rebuilt from a journal ctx)."""
    call = direction == "call"
    rs = lv.get("rs20")
    vr = lv.get("vol_ratio")
    dl = (pk or {}).get("delta", lv.get("delta"))
    atr = lv.get("atr_pct")
    ts = lv.get("strength", lv.get("trend_str"))
    ext = None
    if lv.get("ema20") and lv.get("px"):
        ext = (float(lv["px"]) - float(lv["ema20"])) / float(lv["ema20"]) * (1 if call else -1)
    elif lv.get("ext20") is not None:
        ext = float(lv["ext20"])
    return {
        "rs_aligned":   None if rs is None else ((rs > 0) == call),
        "vol_up":       None if vr is None else vr >= 1.0,
        "delta_40":     None if dl is None else float(dl) >= 0.40,
        "not_extended": None if ext is None else ext <= 0.03,
        "strong_trend": None if ts is None else float(ts) >= 0.01,
        "calm_range":   None if atr is None else float(atr) < 0.03,
        "_ext20":       None if ext is None else round(ext, 4),
    }


def _swing_learn_rows() -> list:
    rows = [r for r in _journal() if r.get("kind") == "swing_paper"][-20:]
    out = []
    for r in rows:
        c = r.get("ctx") or {}
        conds = c.get("conds") or _swing_conditions(c, {"delta": c.get("delta")}, r.get("dir") or "call")
        out.append((conds, float(r.get("pct") or 0)))
    return out


def _swing_learned_filters() -> list:
    """Conditions where trades WITHOUT it lost money on average while trades WITH
    it made money (2+ trades each side). Returns [(cond, need, text)], strongest first."""
    if not SWING_LEARN:
        return []
    rows = _swing_learn_rows()
    # v14.18: 3-vs-4-trade "lessons" were blocking setups (AAPL/BAC/NVDA). No
    # learned filter applies until the journal holds SWING_LEARN_MIN_TRADES trades.
    if len(rows) < SWING_LEARN_MIN_TRADES:
        return []
    found = []
    for cond in _COND_LABEL:
        yes = [p for c, p in rows if c.get(cond) is True]
        no = [p for c, p in rows if c.get(cond) is False]
        if len(yes) < SWING_LEARN_MIN_EACH or len(no) < SWING_LEARN_MIN_EACH:
            continue
        ay, an = sum(yes) / len(yes), sum(no) / len(no)
        if ay > 0 > an:
            found.append((ay - an, cond, True,
                          f"WITH '{_COND_LABEL[cond]}': avg {ay:+.1%} over {len(yes)} | "
                          f"WITHOUT: avg {an:+.1%} over {len(no)}"))
        elif an > 0 > ay:
            found.append((an - ay, cond, False,
                          f"WITHOUT '{_COND_LABEL[cond]}': avg {an:+.1%} over {len(no)} | "
                          f"WITH: avg {ay:+.1%} over {len(yes)}"))
    found.sort(reverse=True)
    return [(c, need, t) for _, c, need, t in found[:SWING_LEARN_MAX_FILTERS]]


def _swing_learned_block(conds: dict) -> str:
    """'' if the candidate passes every learned filter, else the reason."""
    for cond, need, txt in _swing_learned_filters():
        v = conds.get(cond)
        if v is not None and v != need:
            return f"Lesson from past paper trades — {txt}."
    return ""


def _swing_similarity(conds: dict) -> tuple:
    """How many conditions this candidate shares with past winners (conditions
    where winners had that value more often than losers). Returns (score, text)."""
    rows = _swing_learn_rows()
    wins = [c for c, p in rows if p > 0]
    losses = [c for c, p in rows if p <= 0]
    if not wins:
        return 0, "no winners on record yet"
    hits = []
    for cond, lbl in _COND_LABEL.items():
        v = conds.get(cond)
        if v is None:
            continue
        rw = sum(1 for c in wins if c.get(cond) is v) / len(wins)
        rl = (sum(1 for c in losses if c.get(cond) is v) / len(losses)) if losses else 0.0
        if rw > rl:
            hits.append(lbl if v else "NOT " + lbl)
    return len(hits), (f"{len(hits)} match(es) — " + "; ".join(hits)) if hits else "0 matches"


def _swing_lesson_text(rec: dict, p: dict) -> str:
    """What went right/wrong + the fix the system now applies."""
    jr = {"kind": "swing_paper", "pct": rec["pct"], "peak": p.get("peak"), "trough": p.get("trough"),
          "exit_reason": rec.get("reason"), "dir": p.get("direction"), "days": rec.get("days"),
          "ctx": p.get("ctx") or {}}
    code, why = _journal_why(jr)
    conds = (p.get("ctx") or {}).get("conds") or {}
    had = [_COND_LABEL[c] for c, v in conds.items() if v is True and c in _COND_LABEL]
    missing = [_COND_LABEL[c] for c, v in conds.items() if v is False and c in _COND_LABEL]
    flt = _swing_learned_filters()
    if rec["pct"] > 0:
        out = (f"🧠 **What worked:** {'; '.join(why)}.\n"
               f"Conditions it had: {', '.join(had) or 'n/a'} — the scan now ranks look-alikes FIRST.")
    else:
        fix = {"FAILED_FAST": f"not-working exit (out after day 1 if never +{SWING_NOTWORK_PEAK:.0%} "
                              f"and down {SWING_NOTWORK_LOSS:.0%}) keeps this to a small loss",
               "WRONG_WAY": f"stop now -{SWING_STOP_PCT:.0%} + not-working exit cap the damage",
               "NO_FOLLOW": "not-working exit cuts stalled trades early",
               "GAVE_BACK": "break-even lock at +10% and +10% locked at +20%",
               "CONTRACT": "contract picker prefers delta closer to 0.45"}.get(code, _FIX.get(code, "reviewed"))
        out = (f"🧠 **What went wrong ({code}):** {'; '.join(why)}.\n"
               f"Missing conditions: {', '.join(missing) or 'none flagged'}\n"
               f"**Fix in place for the next trade:** {fix}.")
    if flt:
        out += "\n**Active learned filters:** " + " || ".join(t for _, _, t in flt)
    else:
        out += (f"\nLearned filters: none yet (each condition needs {SWING_LEARN_MIN_EACH}+ trades "
                f"with AND without it before the system acts on it).")
    return out


def swing_paper_scan():
    """3:45 PM (daily candle essentially closed): paper-enter watchlist setups
    whose trigger is live and aligned with the market. Same caps as live."""
    # v14.15: test EVERY swing ticker (not just the 3 watchlist names) so the
    # track record builds faster. Members still only see the top-3 watchlist.
    tickers = list(SWING_TICKERS)
    bo, why = _swing_entry_blackout_today()
    spy = None
    try:
        spy = _swing_levels("SPY")
    except Exception:
        pass
    trig = []
    for tk in tickers:
        try:
            lv = _swing_levels(tk)
        except Exception:
            lv = None
        if lv and lv["trigger"] and lv["direction"] and _swing_regime_ok(lv["direction"], spy):
            trig.append(lv)
    # v14.17: rank by similarity to past WINNERS first (pre-contract conditions)
    trig.sort(key=lambda lv: (-_swing_similarity(_swing_conditions(lv, {}, lv["direction"]))[0],
                              lv["setup"] != "PULLBACK", -lv["strength"]))
    log.info(f"PAPER scan 3:45: {len(trig)} of {len(tickers)} watchlist setups triggered")
    if bo:
        if trig:
            log.info(f"PAPER scan: blackout ({why}) — {len(trig)} triggered setups not entered")
        return
    for lv in trig:
        swing_paper_entry(lv)


def swing_paper_entry(lv: dict) -> bool:
    b = _paper_book()
    tk, direction = lv["ticker"], lv["direction"]
    wk = _iso_week_key()
    if any(p.get("ticker") == tk for p in b["open"]):
        return False                     # one position per stock — no doubling up
    if len(b["open"]) >= SWING_PAPER_MAX_OPEN or int(b["week"].get(wk) or 0) >= SWING_PAPER_MAX_WEEK:
        return False
    if _swing_earnings_within_48h(tk):
        log.info(f"PAPER skip {tk}: earnings inside {SWING_EARNINGS_DAYS} days")
        return False
    dg = {}
    occ, k, ask, exp = swing_select_contract(tk, direction, dg, enforce_budget=False)
    if not occ:
        b["stats"]["skips"] = int(b["stats"].get("skips") or 0) + 1
        _paper_save(b)
        _paper_dm(f"⏭️ **{tk} {direction.upper()} triggered — no paper entry.** "
                  f"{lv['setup']}: {lv['plan']}.\nContract search: {_swing_diag_line(dg)}", b)
        return False
    pk = dg.get("pick") or {}
    _conds = _swing_conditions(lv, pk, direction)
    _blk = _swing_learned_block(_conds)
    if _blk:
        b["stats"]["skips"] = int(b["stats"].get("skips") or 0) + 1
        _paper_save(b)
        _paper_dm(f"🧠 **{tk} {direction.upper()} {lv['setup']} skipped — matches a LOSING pattern.**\n"
                  f"{_blk}\nThe system only takes setups that look like its winners.", b)
        return False
    pos = {"ticker": tk, "direction": direction, "occ": occ, "strike": k, "exp": exp,
           "entry": float(ask), "entry_date": datetime.now(ET).date().isoformat(),
           "setup": lv["setup"], "plan": lv["plan"], "spot_in": lv["px"],
           "peak": 0.0, "trough": 0.0, "stage": 0, "floor": None, "rec": False,
           "trimmed": False, "trim_pct": None, "cref": None, "last_bid": None,
           "ctx": {"rs20": lv.get("rs20"), "ret20": lv.get("ret20"), "vol_ratio": lv.get("vol_ratio"),
                   "atr_pct": lv.get("atr_pct"), "trend_str": round(float(lv.get("strength") or 0), 4),
                   "delta": pk.get("delta"), "dte": pk.get("dte"), "otm": pk.get("otm_pct"),
                   "spread": pk.get("spread_pct"), "with_spy": True,
                   "ext20": _conds.get("_ext20"), "conds": {c: v for c, v in _conds.items()
                                                           if not c.startswith("_")},
                   "live_qty": _position_size(ask, scale=0.5)}}
    b["open"].append(pos)
    b["week"] = {wk: int(b["week"].get(wk) or 0) + 1}
    _paper_save(b)
    qty_real = _position_size(ask, scale=0.5)
    _paper_dm(
        f"🟢 **PAPER ENTRY — {tk} {direction.upper()}** ({lv['setup']})\n"
        f"Why: {lv['plan']} (stock ${lv['px']:.2f})\n"
        f"Contract: **{_fmt_occ(occ)}** (exp {exp}, {pk.get('dte')} DTE, delta {pk.get('delta')}, "
        f"{pk.get('otm_pct', 0):+.0%} OTM)\n"
        f"Sim fill: ${ask:.2f} at the ask (bid ${pk.get('bid', 0):.2f}, spread {pk.get('spread_pct', 0):.0%}) "
        + (f"— live sizing would buy {qty_real} contract(s) = ${ask * 100 * qty_real:.0f}\n" if qty_real
           else "— too expensive for the live account today (tracked anyway to prove the setup)\n") +
        f"Plan: -{SWING_STOP_PCT:.0%} stop on 15-min closes (-{SWING_HARD_STOP:.0%} hard), "
        f"out after day 1 if never +{SWING_NOTWORK_PEAK:.0%} and down {SWING_NOTWORK_LOSS:.0%}, "
        f"break-even at +10%, +10% locked at +20%, half off at +30%, +100% target.\n"
        f"Looks like past winners: {_swing_similarity(_conds)[1]}\n"
        f"Week: {b['week'][wk]}/{SWING_PAPER_MAX_WEEK} | open {len(b['open'])}/{SWING_PAPER_MAX_OPEN}", b)
    return True


SWING_PAPER_MAX_OPEN = int(os.environ.get("SWING_PAPER_MAX_OPEN", "5"))
SWING_PAPER_MAX_WEEK = int(os.environ.get("SWING_PAPER_MAX_WEEK", "5"))


def _paper_close(b: dict, p: dict, bid: float, reason: str) -> dict:
    fill = float(p["entry"])
    pnl = (bid - fill) / fill
    res = 0.5 * float(p["trim_pct"]) + 0.5 * pnl if p.get("trimmed") and p.get("trim_pct") is not None else pnl
    try:
        days = (datetime.now(ET).date() - date.fromisoformat(p["entry_date"])).days
    except Exception:
        days = None
    rec = {"ticker": p["ticker"], "dir": p["direction"], "setup": p.get("setup"), "occ": p["occ"],
           "entry": fill, "exit": round(bid, 2), "pct": round(res, 4), "peak": round(p.get("peak") or 0, 4),
           "days": days, "reason": reason, "closed": datetime.now(ET).date().isoformat()}
    b["closed"] = ((b.get("closed") or []) + [rec])[-40:]
    try:
        _sp = _spot_price(p["ticker"])
        _si = float(p.get("spot_in") or 0)
        _fav = ((_sp - _si) / _si * (1 if p["direction"] == "call" else -1)) if (_sp and _si) else None
        journal_add({"kind": "swing_paper", "ticker": p["ticker"], "dir": p["direction"],
                     "setup": p.get("setup"), "occ": p["occ"], "entry": fill, "exit": round(bid, 2),
                     "pct": round(res, 4), "peak": round(float(p.get("peak") or 0), 4),
                     "trough": round(float(p.get("trough") or 0), 4), "exit_reason": reason,
                     "opened": p.get("entry_date"), "closed": rec["closed"], "days": days,
                     "plan": p.get("plan"), "spot_in": _si, "spot_out": _sp,
                     "stock_fav": round(_fav, 4) if _fav is not None else None,
                     "trimmed": bool(p.get("trimmed")), "ctx": p.get("ctx") or {}})
    except Exception as _je:
        log.warning(f"journal (paper) failed: {_je}")
    try:
        rec["lesson"] = _swing_lesson_text(rec, p)
    except Exception as _le:
        log.warning(f"lesson build failed: {_le}")
    stt = b["stats"]
    stt["n"] = int(stt.get("n") or 0) + 1
    stt["w" if res > 0 else "l"] = int(stt.get("w" if res > 0 else "l") or 0) + 1
    stt["sum_pct"] = round(float(stt.get("sum_pct") or 0) + res, 4)
    return rec


def swing_paper_monitor():
    """Manage open paper swings with the live swing rules (throttled 60s)."""
    b = _paper_book()
    if not b["open"]:
        return
    st0 = load_state()
    if time_module.time() - float(st0.get("paper_mon_ts") or 0) < 60:
        return
    with _state_lock:
        st1 = load_state(); st1["paper_mon_ts"] = time_module.time(); _commit(st1)
    now = datetime.now(ET)
    quotes = _option_quotes_bulk([p["occ"] for p in b["open"]])
    keep, events, closes = [], [], []
    for p in b["open"]:
        q = quotes.get(p["occ"].replace(" ", "")) or {}
        bid = float(q.get("bid") or 0)
        if bid <= 0:
            keep.append(p)
            continue
        fill = float(p["entry"])
        pnl = (bid - fill) / fill
        p["last_bid"] = bid
        p["peak"] = max(float(p.get("peak") or 0), pnl)
        p["trough"] = min(float(p.get("trough") or 0), pnl)
        cref = f"{now.date().isoformat()} {now.hour}:{now.minute // 15}"
        new_bucket = p.get("cref") != cref
        p["cref"] = cref
        floor = p.get("floor")
        try:
            dte = (date.fromisoformat(p["exp"]) - now.date()).days
        except Exception:
            dte = 99
        reason = None
        if pnl <= -SWING_HARD_STOP:
            reason = f"hard stop -{SWING_HARD_STOP:.0%} (resting GTC)"
        elif floor is not None and pnl <= float(floor):
            reason = f"trail floor {float(floor):+.0%} hit"
        elif new_bucket and pnl <= -SWING_STOP_PCT:
            reason = f"15-min close below -{SWING_STOP_PCT:.0%}"
        elif (str(p.get("entry_date") or "") < now.date().isoformat()
              and p["peak"] < SWING_NOTWORK_PEAK and pnl <= -SWING_NOTWORK_LOSS):
            reason = (f"not working — never reached +{SWING_NOTWORK_PEAK:.0%}, "
                      f"down {pnl:.0%} after day 1")
        elif pnl >= SWING_TARGET_PCT:
            reason = "+100% target"
        elif dte <= 7:
            reason = f"expiry in {dte} days — time exit"
        if reason:
            closes.append(_paper_close(b, p, bid, reason))
            continue
        if (not p.get("rec") and p["trough"] <= -0.15 and pnl >= 0 and int(p.get("stage") or 0) == 0):
            p["rec"] = True
            p["floor"] = max(float(floor) if floor is not None else -1.0, -0.15)
            events.append(f"🔄 {p['ticker']} dipped {p['trough']:+.0%} and came back — floor raised to -15%")
        if not p.get("trimmed") and p["peak"] >= SWING_TRIM_AT:
            p["trimmed"] = True
            p["trim_pct"] = round(pnl, 4)
            p["floor"] = max(float(p.get("floor") if p.get("floor") is not None else -1.0), 0.25)
            events.append(f"✂️ {p['ticker']} hit +30% — half sold at ${bid:.2f} ({pnl:+.0%}), "
                          f"floor now +25% on the rest")
        want = 0
        for i, (thr, lock) in enumerate(SWING_LADDER, start=1):
            if p["peak"] >= thr:
                want = i
        if want > int(p.get("stage") or 0):
            lock = SWING_LADDER[want - 1][1]
            p["stage"] = want
            nf = max(float(p.get("floor") if p.get("floor") is not None else -1.0), lock)
            if p.get("floor") is None or nf > float(p["floor"]):
                p["floor"] = nf
                events.append(f"🔔 {p['ticker']} peak {p['peak']:+.0%} — floor stepped to {nf:+.0%} "
                              f"(now {pnl:+.0%}, bid ${bid:.2f})")
        keep.append(p)
    b["open"] = keep
    _paper_save(b)
    for rec in closes:
        stt = b["stats"]
        _paper_dm(f"{'✅' if rec['pct'] > 0 else '❌'} **PAPER EXIT — {rec['ticker']} {rec['dir'].upper()}** "
                  f"({rec['setup']}) — {rec['reason']}\n"
                  f"${rec['entry']:.2f} → ${rec['exit']:.2f} | result **{rec['pct']:+.1%}** "
                  f"(peak {rec['peak']:+.0%}, {rec['days']} days)\n"
                  f"Paper record: {stt['w']}W / {stt['l']}L | avg {stt['sum_pct'] / max(stt['n'], 1):+.1%} per trade"
                  + (("\n" + rec["lesson"]) if rec.get("lesson") else ""), b)
    if events:
        _paper_dm("\n".join(events), b)


def swing_paper_daily_summary():
    b = _paper_book()
    wl = load_state().get("swing_wl") or {}
    today_s = datetime.now(ET).date().isoformat()
    lines = [f"📒 **Swing paper test — {today_s}**"]
    if wl.get("date") == today_s and wl.get("tickers"):
        lines.append("Watchlist: " + ", ".join(wl["tickers"]))
    if b["open"]:
        lines.append("**Open:**")
        for p in b["open"]:
            lb = p.get("last_bid")
            pn = ((float(lb) - float(p["entry"])) / float(p["entry"])) if lb else None
            fl = p.get("floor")
            lines.append(f"• {p['ticker']} {p['direction'].upper()} {_fmt_occ(p['occ'])} — in ${float(p['entry']):.2f}"
                         + (f", now ${float(lb):.2f} ({pn:+.1%})" if lb else "")
                         + f", peak {float(p.get('peak') or 0):+.0%}, floor "
                         + (f"{float(fl):+.0%}" if fl is not None else "-30% (15-min close)")
                         + (" | half trimmed" if p.get("trimmed") else "")
                         + f" | since {p['entry_date']}")
    else:
        lines.append("No open paper swings.")
    stt = b["stats"]
    if stt.get("n"):
        lines.append(f"**Record:** {stt['w']}W / {stt['l']}L ({stt['w'] / stt['n']:.0%} win) | "
                     f"avg {stt['sum_pct'] / stt['n']:+.1%} per trade | {stt.get('skips', 0)} triggers skipped (no contract)")
        for r in (b.get("closed") or [])[-3:]:
            lines.append(f"  · {r['ticker']} {r['setup']} {r['pct']:+.1%} ({r['reason']})")
    else:
        lines.append(f"Record: no closed paper trades yet | {stt.get('skips', 0)} triggers skipped (no contract)")
    lines.append(f"Week slots: {int(b['week'].get(_iso_week_key()) or 0)}/{SWING_PAPER_MAX_WEEK}")
    _paper_dm("\n".join(lines), b)


def swing_execute_entry(ticker: str, direction: str, reason: str) -> bool:
    """Full swing entry: caps + blackouts re-checked, sized by tier, GTC
    bracket (disaster stop -40%, target +100%) rests at broker; -30%
    candle-close stop + trail + trim are software-managed."""
    bo, why = _swing_entry_blackout_today()
    if bo:
        log.info(f"SWING blocked: {why}")
        return False
    if _swing_week_count() >= SWING_MAX_PER_WEEK:
        return False
    plist = _swing_positions()
    if len(plist) >= SWING_MAX_ACTIVE or any(p.get("ticker") == ticker for p in plist):
        return False
    if _swing_earnings_within_48h(ticker):
        log.info(f"SWING passed {ticker} {direction}: earnings inside {SWING_EARNINGS_DAYS} days")
        return False
    occ, strike, ask, exp = swing_select_contract(ticker, direction)
    if not occ:
        log.info(f"SWING passed {ticker} {direction}: no contract fit the budget/liquidity rules")
        return False
    qty = _position_size(ask, scale=0.5)   # v14.7: swings are ALWAYS half-size
    if qty == 0:
        log.info(f"SWING passed {ticker} {direction}: ${ask:.2f} exceeds the tier allocation")
        return False
    _tt_sweep_closing_orders(occ)
    fill = enter_trade(occ, qty)
    if not fill:
        return False
    disaster = _tick(fill * (1 - SWING_HARD_STOP))
    target   = _tick(fill * (1 + SWING_TARGET_PCT))
    oco_id, _ = place_oco_bracket(occ, fill, qty, trigger_override=disaster,
                                  target_override=target, tif="GTC")
    if not oco_id:
        send_emergency_dm(f"SWING {occ}: GTC bracket failed — software stops only!",
                          prefix="🚨 **TPP PROTECTION ALERT** 🚨")
    pos = {"occ_symbol": occ, "ticker": ticker, "direction": direction,
           "qty": qty, "fill_price": fill, "expiry": exp,
           "entry_ts": time_module.time(), "oco_id": oco_id,
           "peak_pnl": 0.0, "trough_pnl": 0.0, "stage": 0, "floor": disaster,
           "trimmed": False, "milestones": [], "recovery": False,
           "candle_ref": None, "entry_date": datetime.now(ET).date().isoformat()}
    plist.append(pos)
    _swing_save_positions(plist)
    _swing_bump_week_count()
    post_to_discord(
        SWING_CHANNEL,
        f"@everyone\n\n🟢 **SWING — {ticker} {direction.upper()}** _(half-size allocation — overnight-risk safeguard)_\n\n"
        f"**Contract:** {_fmt_occ(occ)} (exp {exp})\n"
        f"✅ **Fill:** ${fill:.2f} × {qty} (${fill * 100 * qty:.0f} total)\n"
        f"**Target:** ${target:.2f} (+100%) — GTC bracket resting at broker\n"
        f"**Risk plan:** -{SWING_STOP_PCT:.0%} stop on 15-min candle CLOSES | "
        f"cut early if it never gets going | break-even at +10% | "
        f"**at +30% we auto-sell HALF** and let the rest run\n"
        f"Updates: 9:45 AM check-in + 3:45 PM pre-close + milestone alerts\n\n{reason}",
    )
    try:
        post_chart_to_discord(SWING_CHANNEL, ticker,
                              caption=f"📈 **{ticker}** — the daily setup behind this swing")
    except Exception:
        pass
    return True


def _next_friday() -> date:
    today = datetime.now(ET).date()
    now   = datetime.now(ET)
    days  = (4 - today.weekday()) % 7 or 7
    if today.weekday() == 3 and now.hour >= 14:
        days += 7
    return today + timedelta(days=days)


def _spot_price(ticker: str) -> float | None:
    """Last trade from Alpaca with feed fallback; quote midpoint backup. (IEX quotes are sparse for some symbols; TT market-data is 403.)"""
    key = os.environ.get("ALPACA_API_KEY", "")
    sec = os.environ.get("ALPACA_API_SECRET") or os.environ.get("ALPACA_SECRET_KEY", "")
    hdr = {"APCA-API-KEY-ID": key, "APCA-API-SECRET-KEY": sec}
    for feed in ("iex", "sip", None):
        try:
            params = {"feed": feed} if feed else {}
            r = requests.get(f"https://data.alpaca.markets/v2/stocks/{ticker}/trades/latest",
                             headers=hdr, params=params, timeout=5)
            if r.status_code == 200:
                px = float(r.json().get("trade", {}).get("p") or 0)
                if px:
                    return px
        except Exception as e:
            log.warning(f"spot trade {ticker} feed={feed}: {e}")
    for feed in ("iex", "sip", None):
        try:
            params = {"feed": feed} if feed else {}
            r = requests.get(f"https://data.alpaca.markets/v2/stocks/{ticker}/quotes/latest",
                             headers=hdr, params=params, timeout=5)
            if r.status_code == 200:
                q = r.json().get("quote", {})
                a = float(q.get("ap") or 0)
                b = float(q.get("bp") or 0)
                if a and b:
                    return (a + b) / 2
        except Exception as e:
            log.warning(f"spot quote {ticker} feed={feed}: {e}")
    log.error(f"No spot price for {ticker} from any source")
    return None

def _live_option_quote(occ_symbol: str) -> dict | None:
    """Option NBBO from Alpaca OPRA (included in Algo Trader Plus).
    Tastytrade REST market-data returns 403 for this OAuth grant, so quotes
    come from Alpaca; orders still go to Tastytrade with the padded symbol."""
    try:
        compact = occ_symbol.replace(" ", "")
        key = os.environ.get("ALPACA_API_KEY", "")
        sec = os.environ.get("ALPACA_API_SECRET") or os.environ.get("ALPACA_SECRET_KEY", "")
        resp = requests.get(
            "https://data.alpaca.markets/v1beta1/options/quotes/latest",
            headers={"APCA-API-KEY-ID": key, "APCA-API-SECRET-KEY": sec},
            params={"symbols": compact},
            timeout=5,
        )
        if resp.status_code == 200:
            q = resp.json().get("quotes", {}).get(compact)
            if q:
                return {"bid": q.get("bp"), "ask": q.get("ap")}
            log.warning("alpaca option quote empty for " + compact)
        else:
            log.warning("alpaca option quote http " + str(resp.status_code) + " for " + compact)
    except Exception as e:
        log.error(f"Quote fetch failed for {occ_symbol}: {e}")
    return None

def _build_occ(ticker: str, expiry: date, strike: float, opt_type: str) -> str:
    return f"{ticker}{expiry.strftime('%y%m%d')}{opt_type}{int(strike * 1000):08d}"


_last_itm_reason = ""


def _select_itm(ticker: str, direction: str, strikes: list, strike_map: dict, spot: float) -> tuple:
    """v14.16 AFFORDABLE selection (replaces v14.13 near-the-money-only).
    Scans every strike from DAY_ITM_MAX_DEPTH in-the-money out to MAX_OTM_PCT
    out-of-the-money. A contract qualifies when: ask DAY_PRICE_MIN-DAY_PRICE_MAX
    ($1-$4), spread <= DAY_SPREAD_MAX (7%) of mid, and it fits the per-trade
    budget. Pick order: (1) IDEAL band $1-$3 -> the one closest to the money
    (moves most with the stock); (2) $3-$4 -> the cheapest. Nothing -> pass."""
    global _last_selection_tier, _last_itm_reason
    _last_selection_tier = None
    _last_itm_reason = ""
    budget = (_sizing_cash() or 0) * DAY_ITM_BUDGET_PCT
    call = direction == "call"
    itm_side = sorted([k for k in strikes if (k < spot if call else k > spot)],
                      key=lambda k: abs(k - spot))[:DAY_ITM_MAX_DEPTH]
    otm_side = [k for k in strikes if (k >= spot if call else k <= spot)
                and abs(k - spot) / spot <= MAX_OTM_PCT]
    scan = sorted(set(itm_side + otm_side), key=lambda k: abs(k - spot))
    quotes = _option_quotes_bulk([strike_map[k] for k in scan]) if scan else {}
    ideal, upper = [], []
    n_exp, n_spread, n_cheap, n_budget, n_noq = 0, 0, 0, 0, 0
    for k in scan:
        occ = strike_map[k]
        q = quotes.get(occ.replace(" ", "")) or _live_option_quote(occ)
        if not q:
            n_noq += 1
            continue
        ask = float(q.get("ask") or 0)
        bid = float(q.get("bid") or 0)
        if ask <= 0 or bid <= 0:
            n_noq += 1
            continue
        mid = (ask + bid) / 2.0
        if ask > DAY_PRICE_MAX:
            n_exp += 1
            continue
        if ask < DAY_PRICE_MIN:
            n_cheap += 1
            continue
        if (ask - bid) / mid > DAY_SPREAD_MAX:
            n_spread += 1
            continue
        if ask * 100 > budget:
            n_budget += 1
            continue
        row = (abs(k - spot), k, occ, ask)
        (ideal if DAY_IDEAL_MIN <= ask <= DAY_IDEAL_MAX else upper).append(row)
    pick, band = None, ""
    if ideal:
        pick = min(ideal)                       # closest to the money inside $1-$3
        band = f"Ideal ${DAY_IDEAL_MIN:.2f}-${DAY_IDEAL_MAX:.2f}"
    elif upper:
        pick = min(upper, key=lambda r: r[3])   # cheapest $3-$4
        band = f"Upper ${DAY_IDEAL_MAX:.2f}-${DAY_PRICE_MAX:.2f}"
    if pick:
        _, k, occ, ask = pick
        itm = (spot - k) if call else (k - spot)
        where = (f"${itm:.2f} in-the-money" if itm > 0.01 else
                 "at-the-money" if itm > -0.01 else f"{-itm / spot:.1%} out-of-the-money")
        _last_selection_tier = f"{band} · {where}"
        log.info(f"DAY pick {occ} ask {ask} ({_last_selection_tier}, budget ${budget:.0f})")
        return occ, k, ask
    _last_itm_reason = (f"no {ticker} contract between ${DAY_PRICE_MIN:.2f}-${DAY_PRICE_MAX:.2f} with spread "
                        f"<= {DAY_SPREAD_MAX:.0%} within {MAX_OTM_PCT:.0%} of the stock "
                        f"({n_exp} over ${DAY_PRICE_MAX:.2f}, {n_cheap} under ${DAY_PRICE_MIN:.2f}, "
                        f"{n_spread} wide spread, {n_budget} over ${budget:.0f} budget)")
    log.info("DAY selection: " + _last_itm_reason)
    return None, None, None


def _select_lab(ticker: str, direction: str, strikes: list, strike_map: dict, spot: float) -> tuple:
    """v14.23: the lab's edge needs a contract that MOVES with the stock (~0.4-0.6
    delta). Closest-to-the-money strike within LAB_MAX_ITM in / LAB_MAX_OTM out
    whose ask is <= LAB_PRICE_MAX ($6), fits the budget, spread <= DAY_SPREAD_MAX."""
    global _last_selection_tier, _last_itm_reason
    _last_selection_tier, _last_itm_reason = None, ""
    budget = (_sizing_cash() or 0) * LAB_BUDGET_PCT
    call = direction == "call"
    mny = lambda k: ((spot - k) if call else (k - spot)) / spot      # + = in the money
    scan = sorted([k for k in strikes if -LAB_MAX_OTM <= mny(k) <= LAB_MAX_ITM], key=lambda k: abs(k - spot))
    quotes = _option_quotes_bulk([strike_map[k] for k in scan]) if scan else {}
    n_exp = n_spread = n_budget = n_noq = 0
    for k in scan:
        occ = strike_map[k]
        q = quotes.get(occ.replace(" ", "")) or _live_option_quote(occ)
        ask = float((q or {}).get("ask") or 0)
        bid = float((q or {}).get("bid") or 0)
        if ask <= 0 or bid <= 0:
            n_noq += 1
            continue
        if ask > LAB_PRICE_MAX or ask < DAY_PRICE_MIN:
            n_exp += 1
            continue
        if (ask - bid) / ((ask + bid) / 2.0) > DAY_SPREAD_MAX:
            n_spread += 1
            continue
        if ask * 100 > budget:
            n_budget += 1
            continue
        m_ = mny(k)
        _last_selection_tier = ("at-the-money" if abs(m_) < 0.001 else
                                f"{m_:.1%} in-the-money" if m_ > 0 else f"{-m_:.1%} out-of-the-money")
        _last_selection_tier = f"Near-the-money (max ${LAB_PRICE_MAX:.2f}) · {_last_selection_tier}"
        log.info(f"LAB pick {occ} ask {ask} ({_last_selection_tier}, budget ${budget:.0f})")
        return occ, k, ask
    # v14.24 CHEAPER FALLBACK: nothing near the money fit -> go further out of
    # the money for a cheaper contract instead of passing on the setup.
    near = set(scan)
    fb_scan = sorted([k for k in strikes if k not in near and -LAB_FALLBACK_MAX_OTM <= mny(k) < -LAB_MAX_OTM],
                     key=lambda k: abs(k - spot))
    fb_quotes = _option_quotes_bulk([strike_map[k] for k in fb_scan]) if fb_scan else {}
    f_exp = f_cheap = f_spread = f_budget = f_noq = 0
    for k in fb_scan:
        occ = strike_map[k]
        q = fb_quotes.get(occ.replace(" ", "")) or _live_option_quote(occ)
        ask = float((q or {}).get("ask") or 0)
        bid = float((q or {}).get("bid") or 0)
        if ask <= 0 or bid <= 0:
            f_noq += 1
            continue
        if ask > LAB_PRICE_MAX:
            f_exp += 1
            continue
        if ask < LAB_FALLBACK_MIN:
            f_cheap += 1
            break          # walking further out only gets cheaper — stop here
        if (ask - bid) / ((ask + bid) / 2.0) > DAY_SPREAD_MAX:
            f_spread += 1
            continue
        if ask * 100 > budget:
            f_budget += 1
            continue
        _last_selection_tier = (f"Cheaper fallback (near-the-money over ${LAB_PRICE_MAX:.2f}) · "
                                f"{-mny(k):.1%} out-of-the-money")
        log.info(f"LAB fallback pick {occ} ask {ask} ({_last_selection_tier}, budget ${budget:.0f})")
        return occ, k, ask
    _last_itm_reason = (f"no {ticker} contract at or under ${LAB_PRICE_MAX:.2f} within "
                        f"{LAB_FALLBACK_MAX_OTM:.0%} of the stock (near the money: {n_exp} over the price cap, "
                        f"{n_spread} wide spread, {n_budget} over the ${budget:.0f} budget, {n_noq} no quote; "
                        f"further out: {f_exp} over cap, {f_cheap} under ${LAB_FALLBACK_MIN:.2f}, "
                        f"{f_spread} wide spread, {f_budget} over budget)")
    log.info("LAB selection: " + _last_itm_reason)
    return None, None, None


def select_contract(ticker: str, direction: str) -> tuple:
    """ATM->OTM walk. Parses nested chain data.items[].expirations[].strikes[], uses strike own OCC."""
    expiry   = _next_friday()
    exp_str  = expiry.strftime("%Y-%m-%d")
    side_key = "call" if direction == "call" else "put"
    spot = _spot_price(ticker)
    if not spot:
        log.error(f"No spot price for {ticker}")
        return None, None, None
    resp = requests.get(
        f"{TT_BASE}/option-chains/{ticker}/nested",
        headers=_tt_headers(),
        params={"expiration-date": exp_str},
        timeout=10,
    )
    if resp.status_code != 200:
        log.error(f"Chain fetch failed for {ticker}: {resp.status_code}")
        return None, None, None
    items = resp.json().get("data", {}).get("items", [])
    strike_map = {}
    for it in items:
        for exp in it.get("expirations", []):
            if exp.get("expiration-date") != exp_str:
                continue
            for stk in exp.get("strikes", []):
                sym = stk.get(side_key)
                try:
                    sp = float(stk.get("strike-price"))
                except (TypeError, ValueError):
                    continue
                if sym and sp:
                    strike_map[sp] = sym  # TT-native symbol (padded, keep spaces)
    if not strike_map:
        log.error(f"No strikes parsed for {ticker} {exp_str} items={len(items)}")
        return None, None, None
    strikes = sorted(strike_map.keys())
    atm     = min(strikes, key=lambda s: abs(s - spot))
    ai      = strikes.index(atm)
    ordered = strikes[ai:] if direction == "call" else list(reversed(strikes[:ai + 1]))
    if DAY_ENGINE == "lab" and ticker in LAB_TICKERS:
        return _select_lab(ticker, direction, strikes, strike_map, spot)
    if DAY_CONTRACT_MODE == "itm":
        return _select_itm(ticker, direction, strikes, strike_map, spot)

    # v13.5 TWO-TIER SELECTION (user spec): Primary band $0.75-$1.50 (sweet
    # spot $1.00) -> fallback Secondary $1.51-$3.00 (sweet spot $2.00).
    # Liquidity rule: spread <= 5% of MID. Moneyness cap (MAX_OTM_PCT)
    # retained across both bands. Nothing qualifying = NO TRADE.
    global _last_selection_tier
    _last_selection_tier = None
    candidates = []
    for strike in ordered:
        occ   = strike_map[strike]
        quote = _live_option_quote(occ)
        if not quote:
            continue
        ask = float(quote.get("ask") or 0)
        bid = float(quote.get("bid") or 0)
        if ask <= 0:
            continue
        mid = (ask + bid) / 2.0
        spread_mid = (ask - bid) / mid if mid > 0 else 1.0
        if spread_mid > MAX_SPREAD_MID:
            continue
        if abs(strike - spot) / spot > MAX_OTM_PCT:
            continue
        candidates.append((strike, occ, ask))
        if ask < MIN_PREMIUM:
            break   # premiums below the primary floor — chain walked far enough

    primary   = [c for c in candidates if MIN_PREMIUM <= c[2] <= MAX_PREMIUM]
    secondary = [c for c in candidates if MAX_PREMIUM < c[2] <= SECONDARY_MAX]
    pick, sweet = None, None
    if primary:
        pick, sweet = min(primary, key=lambda c: abs(c[2] - 1.00)), 1.00
        _last_selection_tier = f"Primary ${MIN_PREMIUM:.2f}-${MAX_PREMIUM:.2f}"
    elif secondary:
        pick, sweet = min(secondary, key=lambda c: abs(c[2] - 2.00)), 2.00
        _last_selection_tier = f"Secondary ${MAX_PREMIUM + 0.01:.2f}-${SECONDARY_MAX:.2f}"
    if pick:
        strike, occ, ask = pick
        log.info(f"Contract {occ} ask {ask} ({_last_selection_tier}, sweet ${sweet:.2f}, "
                 f"{abs(strike - spot) / spot:.1%} OTM)")
        return occ, strike, ask
    log.warning(f"No liquidity-passing contract ${MIN_PREMIUM}-${SECONDARY_MAX} for "
                f"{ticker} {direction} within {MAX_OTM_PCT:.0%} OTM — trade will be passed")
    return None, None, None

_last_order_error = None
_last_order_id    = None
_last_order_ask   = None
_boot_ts          = time_module.time()


def _tt_place_order(payload: dict) -> str | None:
    global _last_order_error, _last_order_id
    _last_order_error = None
    _last_order_id    = None
    resp = requests.post(
        f"{TT_BASE}/accounts/{TT_ACCOUNT}/orders",
        headers=_tt_headers(),
        json=payload,
        timeout=10,
    )
    if resp.status_code not in (200, 201):
        log.error(f"Order failed {resp.status_code}: {resp.text}")
        try:
            _err = resp.json().get("error", {})
            _msgs = [e.get("message", "") for e in _err.get("errors", []) if e.get("message")]
            _last_order_error = "; ".join(_msgs) or _err.get("message") or f"HTTP {resp.status_code}"
        except Exception:
            _last_order_error = f"HTTP {resp.status_code}"
        return None
    order_id = str(resp.json()["data"]["order"]["id"])
    log.info(f"Order placed → ID {order_id}")
    _last_order_id = order_id
    return order_id


def _extract_fill_price(order: dict) -> float | None:
    """Fill price from any of the places Tastytrade puts it: leg average,
    per-fill records (weighted), or order-level average. Today's live fill
    (486701499) proved status parses while the price field we read is empty."""
    def _f(v):
        try:
            x = float(v)
            return x if x > 0 else None
        except (TypeError, ValueError):
            return None
    for leg in (order.get("legs") or []):
        p = _f(leg.get("average-fill-price"))
        if p:
            return p
        tot_q = tot_pq = 0.0
        for fl in (leg.get("fills") or []):
            fp, fq = _f(fl.get("fill-price")), _f(fl.get("quantity"))
            if fp and fq:
                tot_pq += fp * fq
                tot_q  += fq
        if tot_q:
            return tot_pq / tot_q
    return _f(order.get("average-fill-price"))


_MONTHS = ["", "JAN", "FEB", "MARCH", "APRIL", "MAY", "JUNE",
           "JULY", "AUG", "SEPT", "OCT", "NOV", "DEC"]


def _fmt_occ(occ: str) -> str:
    """OCC symbol -> member-readable: 'NVDA  260724P00205000' -> 'NVDA JULY 24 $205 PUT'."""
    try:
        sym = occ.split()[0]
        tail = occ.replace(" ", "")[len(sym):]
        mo, dy = int(tail[2:4]), int(tail[4:6])
        cp = "CALL" if tail[6].upper() == "C" else "PUT"
        strike = int(tail[7:]) / 1000
        strike_s = f"${strike:.1f}".rstrip("0").rstrip(".") if strike % 1 else f"${int(strike)}"
        return f"{sym} {_MONTHS[mo]} {dy} {strike_s} {cp}"
    except Exception:
        return occ


def _tt_actual_exit_fill(occ: str) -> tuple[float | None, int]:
    """v14.1: today's real Sell-to-Close fills for a symbol from the TT
    transactions API — (avg_price, qty) or (None, 0). Replaces bid-guess
    P&L in broker-truth reconciles (Aug 27: estimates overstated -$371 vs
    true -$236)."""
    try:
        r = requests.get(f"{TT_BASE}/accounts/{TT_ACCOUNT}/transactions",
                         headers=_tt_headers(),
                         params={"per-page": 40,
                                 "start-date": datetime.now(ET).strftime("%Y-%m-%d")},
                         timeout=8)
        if r.status_code != 200:
            return None, 0
        tot_q, tot_val = 0, 0.0
        _sym = occ.replace(" ", "")
        for it in (r.json().get("data") or {}).get("items") or []:
            if str(it.get("symbol", "")).replace(" ", "") != _sym:
                continue
            if "Sell" not in str(it.get("action") or it.get("transaction-sub-type") or ""):
                continue
            q = abs(int(float(it.get("quantity") or 0)))
            px = abs(float(it.get("price") or 0))
            if q and px:
                tot_q += q
                tot_val += px * q
        return (tot_val / tot_q, tot_q) if tot_q else (None, 0)
    except Exception as e:
        log.warning(f"actual-fill lookup failed {occ}: {e}")
        return None, 0


_WORKING = {"live", "received", "routed", "in flight", "in-flight", "contingent",
            "cancel requested", "replace requested"}
_CANCELABLE = {"live", "received", "routed", "contingent", "in flight", "in-flight"}


def _tt_working_units(occ: str) -> list | None:
    """v14.15: the protection 'units' working at the broker for this symbol.
    One OCO bracket = ONE unit (its two child orders are also listed under
    /orders with a complex-order-id — those are folded into the parent, the
    old counter saw 1 bracket as 3 and raised false 'stacked' alarms).
    Status is filtered HERE, not trusted to the query string. Each unit:
    {"ep": "orders"|"complex-orders", "id":, "status":, "cancelable": bool}.
    Returns None if the broker could not be read."""
    _sym = occ.replace(" ", "")
    units = []
    for _ep in ("complex-orders", "orders"):
        try:
            # /live = everything working today (plus today's finished ones,
            # filtered out below by status); fall back to the filtered list.
            r = requests.get(f"{TT_BASE}/accounts/{TT_ACCOUNT}/{_ep}/live",
                             headers=_tt_headers(), timeout=8)
            if r.status_code != 200:
                r = requests.get(f"{TT_BASE}/accounts/{TT_ACCOUNT}/{_ep}",
                                 headers=_tt_headers(),
                                 params={"status[]": ["Live", "Received", "Routed", "Contingent",
                                                      "Cancel Requested", "Replace Requested", "In Flight"]},
                                 timeout=8)
            if r.status_code != 200:
                return None
            for it in (r.json().get("data") or {}).get("items") or []:
                if _ep == "orders" and (it.get("complex-order-id") or it.get("complex-order-tag")):
                    continue                     # child of a bracket — counted with its parent
                _legs = list(it.get("legs") or [])
                _kids = list(it.get("orders") or [])
                for _o in _kids:
                    _legs = _legs + list(_o.get("legs") or [])
                if not any(_sym == str(l.get("symbol", "")).replace(" ", "") for l in _legs):
                    continue
                _st = str(it.get("status") or "").strip().lower()
                if not _st and _kids:            # complex order: working if any child is
                    _ks = [str(_o.get("status") or "").strip().lower() for _o in _kids]
                    _st = next((s for s in _ks if s in _WORKING), _ks[0] if _ks else "")
                if _st in _WORKING:
                    units.append({"ep": _ep, "id": it.get("id"), "status": _st,
                                  "cancelable": _st in _CANCELABLE})
        except Exception:
            return None
    return units


def _tt_sweep_closing_orders(occ: str) -> int:
    """v13.7/v14.15: cancel every working protection unit on this symbol
    (brackets are canceled as a whole at the complex endpoint, never leg by
    leg). Returns count of cancel requests the broker accepted."""
    swept = 0
    for u in (_tt_working_units(occ) or []):
        if not u["cancelable"] or not u["id"]:
            continue
        try:
            r = requests.delete(f"{TT_BASE}/accounts/{TT_ACCOUNT}/{u['ep']}/{u['id']}",
                                headers=_tt_headers(), timeout=8)
            if r.status_code in (200, 201, 202, 204):
                swept += 1
                log.info(f"SWEEP: cancel sent for {u['ep'][:-1]} {u['id']} ({occ})")
            else:
                log.warning(f"SWEEP: cancel {u['ep'][:-1]} {u['id']} refused {r.status_code}: {r.text[:160]}")
        except Exception as e:
            log.warning(f"SWEEP cancel failed {u['id']}: {e}")
    return swept


def _tt_count_closing_orders(occ: str) -> int | None:
    """v14.15: number of working protection UNITS (a bracket counts once)."""
    u = _tt_working_units(occ)
    return None if u is None else len(u)


def _clear_closing_orders(occ: str, timeout: float = 6.0) -> bool:
    """v14.14: cancel EVERY working order on this symbol and WAIT until the
    broker confirms none are left (cancels are async). Called before every
    stop raise, trim and close so orders can never stack up and lock the
    contracts (the 'too many pending orders, can't close' problem)."""
    if _tt_count_closing_orders(occ) == 0:
        return True
    for _pass in (1, 2):
        _tt_sweep_closing_orders(occ)
        t0 = time_module.time()
        _lim = timeout if _pass == 1 else timeout * 2
        while time_module.time() - t0 < _lim:
            n = _tt_count_closing_orders(occ)
            if n == 0:
                return True
            if n is None:
                break
            time_module.sleep(0.75)
    n = _tt_count_closing_orders(occ)
    if n:
        log.critical(f"CLEAR: {n} order(s) still working on {occ} after two sweeps")
    return n == 0


_ARM_REFUSE_DM: dict = {}
_ARM_REFUSED_TS: dict = {}


def _arm_guard(occ: str, what: str) -> bool:
    """v14.15 THE NO-STACKING LAW, enforced at the only two functions that
    place closing orders: nothing new is placed while ANY older closing order
    on the symbol is still working. If the old one won't clear, it stays as
    the protection (plus the software stop) and we refuse to add another —
    stacked sells are what lock a position so it can't be closed."""
    n = _tt_count_closing_orders(occ)
    if n == 0:
        return True
    if n is None:
        log.warning(f"ARM GUARD: broker order list unreadable for {occ} — placing {what} anyway")
        return True
    if time_module.time() - _ARM_REFUSED_TS.get(occ, 0) < 30:
        log.warning(f"ARM GUARD: {what} on {occ} refused again (old order still working)")
        return False
    if _clear_closing_orders(occ):
        return True
    _ARM_REFUSED_TS[occ] = time_module.time()
    log.critical(f"ARM GUARD: refused to place {what} on {occ} — {n} older order(s) still working")
    if time_module.time() - _ARM_REFUSE_DM.get(occ, 0) > 300:
        _ARM_REFUSE_DM[occ] = time_module.time()
        send_emergency_dm(f"ORDER GUARD: did NOT place a new {what} on {occ} because an older closing "
                          f"order is still working at the broker and would not cancel. The older order "
                          f"stays as protection and the software stop is active. Check TT Orders if this repeats.")
    return False


def _tt_order_status(order_id: str) -> tuple[str, float | None]:
    """One robust status check. Handles both response shapes (order directly
    under data, or nested under data.order) and case-insensitive statuses.
    Returns (status_lower, fill_price_or_None)."""
    try:
        resp = requests.get(
            f"{TT_BASE}/accounts/{TT_ACCOUNT}/orders/{order_id}",
            headers=_tt_headers(), timeout=5,
        )
        if resp.status_code != 200:
            return f"http_{resp.status_code}", None
        d = resp.json().get("data", {}) or {}
        order = d.get("order", d)
        status = str(order.get("status", "")).strip().lower()
        return status, _extract_fill_price(order)
    except Exception as e:
        return f"error_{e.__class__.__name__}", None


def _resolve_filled_price(order_id: str, fill: float | None) -> float:
    """A confirmed-filled order MUST yield a price. Fall back to the ask we
    placed at (close enough for stop/target math) rather than ever orphaning."""
    if fill:
        log.info(f"FILLED {order_id} @ ${fill:.2f}/share (${fill*100:.0f}/contract)")
        return fill
    fb = _last_order_ask or 0.0
    log.warning(f"FILLED {order_id} but price unreadable — using placement ask ${fb:.2f} as fill estimate")
    return fb


def _tt_poll_fill(order_id: str, timeout: int) -> float | None:
    deadline = time_module.time() + timeout
    first = True
    while time_module.time() < deadline:
        status, fill = _tt_order_status(order_id)
        if first:
            log.info(f"Order {order_id} first poll status: {status}")
            first = False
        if status == "filled":
            return _resolve_filled_price(order_id, fill)
        if status in ("cancelled", "canceled", "rejected", "expired"):
            log.warning(f"Order {order_id}: {status}")
            return None
        time_module.sleep(2)
    # Timeout: one FINAL check. Cancel ONLY a still-working order — a filled
    # order is accepted (with fallback pricing), never cancelled, never orphaned.
    status, fill = _tt_order_status(order_id)
    if status == "filled":
        return _resolve_filled_price(order_id, fill)
    if status in ("live", "received", "routed", "in-flight", "contingent"):
        log.warning(f"Order {order_id} timed out working (status={status}) — cancelling")
        _tt_cancel_order(order_id)
    else:
        log.warning(f"Order {order_id} timed out in state '{status}' — NOT cancelling; check broker")
    return None


def _tt_cancel_order(order_id: str):
    requests.delete(
        f"{TT_BASE}/accounts/{TT_ACCOUNT}/orders/{order_id}",
        headers=_tt_headers(), timeout=5,
    )
    log.info(f"Cancelled order {order_id}")


def enter_trade(occ_symbol: str, qty: int = 1) -> float | None:
    order_id = _tt_place_order({
        "time-in-force": "Day",
        "order-type":    "Market",
        "legs": [{"instrument-type": "Equity Option", "symbol": occ_symbol,
                  "quantity": qty, "action": "Buy to Open"}],
    })
    return _tt_poll_fill(order_id, FILL_TIMEOUT) if order_id else None


def _tick(px: float, side: str = "nearest") -> float:
    """Snap a price to Tastytrade's valid increment grid: $0.05 at/above $3.00,
    $0.01 below. side='down' floors (use for sell limits so the price stays
    marketable); 'up' ceils; default rounds to nearest."""
    if px < 3.00:
        return round(px, 2)
    import math
    if side == "down":
        return round(math.floor(px / 0.05) * 0.05, 2)
    if side == "up":
        return round(math.ceil(px / 0.05) * 0.05, 2)
    return round(round(px / 0.05) * 0.05, 2)


def place_oco_bracket(occ_symbol: str, fill_price: float, qty: int = 1,
                      trigger_override: float | None = None,
                      target_override: float | None = None,
                      tif: str = "Day") -> tuple[str | None, str | None]:
    """v11.7: rest BOTH exits at the broker as one OCO complex order —
    a limit sell at the +40% target and a stop-market underneath. Either leg
    filling cancels the other atomically at the broker. Returns
    (complex_order_id, None) on success, (None, None) on failure (caller
    falls back to plain stop + software target — the pre-v11.7 behavior)."""
    target  = _tick(target_override) if target_override else _tick(fill_price * (1 + DAY_TARGET_PCT))
    trigger = _tick(trigger_override) if trigger_override else _tick(fill_price * (1 - _stop_pct()))
    if not _arm_guard(occ_symbol, "bracket"):
        return None, None
    payload = {
        "type": "OCO",
        "orders": [
            {
                "time-in-force": tif,
                "order-type":    "Limit",
                "price":         str(target),
                "price-effect":  "Credit",
                "legs": [{"instrument-type": "Equity Option", "symbol": occ_symbol,
                          "quantity": qty, "action": "Sell to Close"}],
            },
            {
                "time-in-force": tif,
                "order-type":    "Stop",
                "stop-trigger":  str(trigger),
                "legs": [{"instrument-type": "Equity Option", "symbol": occ_symbol,
                          "quantity": qty, "action": "Sell to Close"}],
            },
        ],
    }
    try:
        r = requests.post(f"{TT_BASE}/accounts/{TT_ACCOUNT}/complex-orders",
                          headers=_tt_headers(), json=payload, timeout=10)
        if r.status_code in (200, 201):
            cid = str(r.json().get("data", {}).get("complex-order", {}).get("id")
                      or r.json().get("data", {}).get("id") or "")
            if cid:
                log.info(f"OCO bracket placed: target ${target} / stop ${trigger} → complex {cid}")
                return cid, None
        log.error(f"OCO bracket rejected {r.status_code}: {r.text[:300]}")
    except Exception as e:
        log.error(f"OCO bracket failed: {e}")
    return None, None


def _cancel_complex_order(complex_id: str | None):
    if not complex_id:
        return
    try:
        requests.delete(f"{TT_BASE}/accounts/{TT_ACCOUNT}/complex-orders/{complex_id}",
                        headers=_tt_headers(), timeout=10)
        log.info(f"Complex order {complex_id} cancelled")
    except Exception as e:
        log.warning(f"Complex cancel {complex_id}: {e}")


def _complex_order_fill(complex_id: str) -> tuple[str | None, float | None]:
    """Inspect an OCO's legs. Returns ('target'|'stop', fill_price) if a leg
    filled, else (None, None)."""
    try:
        r = requests.get(f"{TT_BASE}/accounts/{TT_ACCOUNT}/complex-orders/{complex_id}",
                         headers=_tt_headers(), timeout=8)
        if r.status_code != 200:
            return None, None
        data = r.json().get("data", {})
        orders = (data.get("complex-order", data) or {}).get("orders", []) or []
        for o in orders:
            if str(o.get("status", "")).lower() == "filled":
                kind = "stop" if o.get("stop-trigger") else "target"
                fills = []
                for leg in o.get("legs", []) or []:
                    for f in leg.get("fills", []) or []:
                        try:
                            fills.append((float(f.get("fill-price") or 0),
                                          float(f.get("quantity") or 0)))
                        except Exception:
                            pass
                if fills:
                    tq = sum(q for _, q in fills) or 1
                    px = sum(p * q for p, q in fills) / tq
                else:
                    px = None
                return kind, px
    except Exception as e:
        log.warning(f"Complex status {complex_id}: {e}")
    return None, None


def place_stop_loss(occ_symbol: str, fill_price: float, qty: int = 1,
                    trigger_override: float | None = None) -> str | None:
    sp       = _stop_pct()
    trigger  = _tick(trigger_override) if trigger_override else _tick(fill_price * (1 - sp))
    if not _arm_guard(occ_symbol, "stop"):
        return None
    order_id = _tt_place_order({
        "time-in-force": "Day",
        "order-type":    "Stop",
        "stop-trigger":  str(trigger),
        "legs": [{"instrument-type": "Equity Option", "symbol": occ_symbol,
                  "quantity": qty, "action": "Sell to Close"}],
    })
    if order_id:
        log.info(f"Stop-market: trigger=${trigger} → {order_id}")
    else:
        log.critical(f"STOP LOSS FAILED for {occ_symbol} — MANUAL INTERVENTION NEEDED")
    return order_id


def close_position_tt(occ_symbol: str, reason: str, current_bid: float, qty: int = 1) -> float:
    log.info(f"Closing {occ_symbol} — {reason}")
    # v14.14: nothing may be left resting that could lock the contracts
    _clear_closing_orders(occ_symbol)
    order_id = _tt_place_order({
        "time-in-force": "Day",
        "order-type":    "Limit",
        "price":         str(_tick(current_bid, side="down")),
        "price-effect":  "Credit",
        "legs": [{"instrument-type": "Equity Option", "symbol": occ_symbol,
                  "quantity": qty, "action": "Sell to Close"}],
    })
    fill = _tt_poll_fill(order_id, CLOSE_TIMEOUT) if order_id else None
    if not fill:
        log.warning(f"Limit close not filled in {CLOSE_TIMEOUT}s — escalating to market")
        if order_id:
            _tt_cancel_order(order_id)
        _clear_closing_orders(occ_symbol)
        mkt_id = _tt_place_order({
            "time-in-force": "Day",
            "order-type":    "Market",
            "legs": [{"instrument-type": "Equity Option", "symbol": occ_symbol,
                      "quantity": qty, "action": "Sell to Close"}],
        })
        fill = _tt_poll_fill(mkt_id, FILL_TIMEOUT) if mkt_id else None
    if fill:
        return fill
    # No confirmed fill. Ask the broker whether we are actually flat before
    # declaring ANY outcome — a fabricated exit price detaches state from
    # reality (the phantom-exit bug class).
    try:
        still_open = any(str(p.get("symbol", "")).replace(" ", "") == occ_symbol.replace(" ", "")
                         and float(p.get("quantity") or 0) > 0
                         for p in _tt_open_option_positions())
    except Exception:
        still_open = True   # cannot verify -> assume open, never fake an exit
    if still_open:
        log.critical(f"CLOSE FAILED for {occ_symbol} — position still open at broker")
        send_emergency_dm(f"CLOSE FAILED — {occ_symbol} still open at broker. Will retry next tick.")
        return None
    log.warning(f"Close fill unconfirmed but broker shows flat — using ${current_bid:.2f} approx")
    return current_bid


def cancel_resting_stop(stop_order_id: str | None):
    if stop_order_id:
        _tt_cancel_order(stop_order_id)
        log.info(f"Resting stop {stop_order_id} cancelled")


# ══════════════════════════════════════════════════════════════════════════════
#  POSITION MONITOR
#  Runs past 10:30 AM if position open — no forced flatten at window close
# ══════════════════════════════════════════════════════════════════════════════
def _lab_exit_reason(pos: dict, occ: str, current_bid: float, fill_price: float) -> str | None:
    """v14.23: manage a lab trade on the STOCK exactly like setup_lab._manage:
    stop at the chart level; +1R -> 1 contract exits (LAB_SINGLE_EXIT_R), 2+
    contracts sell half and move the stop to break-even, rest exits at +2R;
    11:30 time limit. Returns an exit reason or None."""
    lab = dict(pos.get("lab") or {})
    tk, d = pos.get("ticker") or "", pos.get("direction")
    try:
        ue, us0 = float(lab["u_entry"]), float(lab["u_stop"])
    except (KeyError, TypeError, ValueError):
        return None
    risk = abs(ue - us0)
    spot = _spot_price(tk)
    if not spot or risk <= 0:
        return None
    sgn = 1 if d == "call" else -1
    cur = float(lab.get("cur_stop") or us0)
    move_r = sgn * (spot - ue) / risk
    if move_r > float(lab.get("peak_r") or 0):
        lab["peak_r"] = round(move_r, 2)
    if (sgn > 0 and spot <= cur) or (sgn < 0 and spot >= cur):
        return (f"{'BREAK-EVEN STOP' if lab.get('be') else 'CHART STOP'} — "
                f"{tk} ${spot:.2f} through ${cur:.2f}")
    if lab.get("be") and move_r >= 2.0:
        return f"TARGET +2R — {tk} ${spot:.2f}"
    if not lab.get("be") and move_r >= LAB_SINGLE_EXIT_R:
        q = int(pos.get("qty") or 1)
        if q < 2:
            return f"TARGET +{LAB_SINGLE_EXIT_R:g}R — {tk} ${spot:.2f} hit the planned exit"
        half = q // 2
        _clear_closing_orders(occ)
        tx = close_position_tt(occ, "+1R half", current_bid, half)
        rem = q - (half if tx else 0)
        _bo, _ = place_oco_bracket(occ, fill_price, rem, trigger_override=_tick(fill_price * (1 - _stop_pct())))
        pos["oco_id"] = _bo
        pos["stop_order_id"] = None if _bo else place_stop_loss(occ, fill_price, rem)
        if tx:
            pos["qty"] = rem
            lab["be"], lab["cur_stop"] = True, round(ue, 2)
            post_to_discord(
                "profits-and-recaps",
                f"✂️ **{_fmt_occ(occ)} — {tk} hit ${lab.get('t1')}: sold {half} of {q} @ ${tx:.2f}** "
                f"(+${(tx - fill_price) * 100 * half:.0f} banked). Stop on the rest moved to break-even "
                f"({tk} ${ue:.2f}); final target {tk} ${lab.get('t2')}.")
    _nw = datetime.now(ET)
    if (_nw.hour, _nw.minute) >= (11, 30):
        return "WINDOW END 11:30 (setup time limit)"
    pos["lab"] = lab
    set_open_position(pos)
    return None


def monitor_open_position():
    pos = get_open_position()
    if not pos:
        return

    now        = datetime.now(ET)
    occ        = pos["occ_symbol"]
    fill_price = float(pos["fill_price"])
    entry_time = datetime.fromisoformat(pos["entry_time"])
    peak_pnl   = float(pos.get("peak_pnl", 0.0))
    _q         = int(pos.get("qty") or 1)

    # v13.8 BROKER-TRUTH CHECK: if the broker shows NO position for this
    # symbol, the trade is OVER regardless of what our state believes — a
    # restart-adopted position can be closed out from under us (Aug 25: the
    # system narrated a sold position for hours). Detect within one tick,
    # announce honestly, reconcile, never ghost.
    if (now - entry_time).total_seconds() > 90:
        try:
            _live_syms = {str(p.get("symbol", "")).replace(" ", "")
                          for p in _tt_open_option_positions()}
            _explained = False
            if occ.replace(" ", "") not in _live_syms:
                # v14.18: our own resting stop/OCO filled -> normal exit path below
                try:
                    if pos.get("oco_id"):
                        _explained = bool(_complex_order_fill(pos["oco_id"])[0])
                    if not _explained and pos.get("stop_order_id"):
                        _explained = str(_tt_order_status(pos["stop_order_id"])[0]).lower() == "filled"
                except Exception:
                    _explained = False
            if occ.replace(" ", "") not in _live_syms and not _explained:
                _real_px, _rq = _tt_actual_exit_fill(occ)
                _bid_now = float((_live_option_quote(occ) or {}).get("bid") or 0)
                _est_px  = _real_px or _bid_now or float(pos.get("floor_trigger") or fill_price)
                _est_tag = "actual fill" if _real_px else "est."
                _pnl_p   = (_est_px - fill_price) / fill_price
                _pnl_d   = (_est_px - fill_price) * 100 * _q
                log.critical(f"BROKER-TRUTH: {occ} no longer held at broker — "
                             f"reconciling (est exit ~${_est_px:.2f})")
                _tt_sweep_closing_orders(occ)
                _hd = ("🔒 **PROFIT LOCKED — " if _pnl_p >= 0 else "🛑 **STOP HIT — ")
                post_to_discord(
                    "day-trade-signals",
                    f"{_hd}{_fmt_occ(occ)}**\n"
                    f"Position CLOSED at the broker @ ${_est_px:.2f} ({_pnl_p:+.1%}). "
                    f"If you followed this trade, close your contracts NOW if you haven't already.",
                )
                post_to_discord(
                    "day-trade-signals",
                    f"{'✅' if _pnl_p >= 0 else '❌'} **{_fmt_occ(occ)} CLOSED** — "
                    f"{'PROFIT LOCKED' if _pnl_p >= 0 else 'STOP LOSS'} (broker)\n"
                    f"Entry: ${fill_price:.2f} → Exit: ${_est_px:.2f} ({_est_tag})\n"
                    f"P&L: {_pnl_p:+.1%} ({'+' if _pnl_d >= 0 else '-'}${abs(_pnl_d):.0f} total on {_q} contract(s))",
                )
                send_emergency_dm(
                    f"BROKER-TRUTH reconcile: {occ} was closed at the broker while "
                    f"state showed it open (est. {_pnl_p:+.1%}). State cleaned; "
                    f"verify fills in TT history.",
                    prefix="⚖️ **TPP RECONCILE**")
                record_trade_result(_pnl_p >= 0, ticker=pos.get("ticker"),
                                    pnl_pct=_pnl_p, pnl_dollar=_pnl_d,
                                    direction=pos.get("direction"),
                                    exit_reason="closed at broker (reconcile)")
                clear_open_position()
                return
        except Exception as _bt_e:
            log.warning(f"broker-truth check failed (non-fatal): {_bt_e}")

    # v11.5: if the resting broker stop has FILLED, that IS the exit — tell
    # members immediately, reconcile state, record the loss. Never let a
    # stop fill pass silently.
    _oco = pos.get("oco_id")
    if _oco:
        _kind, _px = _complex_order_fill(_oco)
        if _kind:
            exit_px = float(_px or (fill_price * (1 + DAY_TARGET_PCT) if _kind == "target"
                                    else float(pos.get("floor_trigger") or fill_price * (1 - _stop_pct()))))
            pnl_d = (exit_px - fill_price) * 100 * _q
            pnl_p = (exit_px - fill_price) / fill_price
            if _kind == "target":
                head = f"🎯 **TARGET HIT — {_fmt_occ(occ)}**"
                body = (f"The +{DAY_TARGET_PCT:.0%} profit target filled at the broker — position CLOSED "
                        f"@ ${exit_px:.2f} ({pnl_p:+.1%}). If you followed this trade, "
                        f"take your profit NOW if you haven't already. 📈")
            elif exit_px > fill_price:
                head = f"🔒 **TRAILING FLOOR HIT — {_fmt_occ(occ)}**"
                body = (f"The ratcheted stop filled at the broker and LOCKED IN the gain — "
                        f"position CLOSED @ ${exit_px:.2f} ({pnl_p:+.1%}). If you followed "
                        f"this trade, close NOW if you haven't already.")
            else:
                head = f"🛑 **STOP HIT — {_fmt_occ(occ)}**"
                body = (f"The stop-loss triggered at the broker and the position is CLOSED "
                        f"@ ${exit_px:.2f} ({pnl_p:+.1%}). If you followed this trade, close "
                        f"your contracts NOW if you haven't already. Loss taken per the risk "
                        f"plan — that's the stop doing its job.")
            post_to_discord("day-trade-signals", f"{head}\n{body}")
            post_to_discord(
                "day-trade-signals",
                f"{'✅' if exit_px > fill_price else '❌'} **{_fmt_occ(occ)} CLOSED** — "
                f"{'TARGET' if _kind == 'target' else ('TRAILING FLOOR' if exit_px > fill_price else 'STOP LOSS')} (broker OCO)\n"
                f"Entry: ${fill_price:.2f} → Exit: ${exit_px:.2f} "
                f"({datetime.now(ET).strftime('%H:%M ET')})\n"
                f"P&L: {pnl_p:+.1%} ({'+' if pnl_d >= 0 else ''}${abs(pnl_d):.0f} total on {_q} contract(s))",
            )
            clear_open_position()
            record_trade_result(win=(exit_px > fill_price), ticker=pos.get("ticker"),
                                pnl_pct=pnl_p, pnl_dollar=pnl_d,
                        direction=pos.get("direction"),
                        exit_reason=("target (broker)" if _kind == "target" else
                                     ("trailing floor (broker)" if exit_px > fill_price else "stop loss (broker)")))
            log.info(f"OCO {_kind} filled — {occ} @ ${exit_px:.2f} ({pnl_p:+.1%})")
            return

    _sid = pos.get("stop_order_id")
    if _sid:
        try:
            _st, _sfill = _tt_order_status(_sid)
        except Exception:
            _st, _sfill = None, None
        if str(_st).lower() == "filled":
            exit_px = float(_sfill or fill_price * (1 - _stop_pct()))
            pnl_d   = (exit_px - fill_price) * 100 * _q
            pnl_p   = (exit_px - fill_price) / fill_price
            post_to_discord(
                "day-trade-signals",
                f"🛑 **STOP HIT — {_fmt_occ(occ)}**\n"
                f"The stop-loss triggered at the broker and the position is CLOSED "
                f"@ ${exit_px:.2f} ({pnl_p:+.1%}). If you followed this trade, close your "
                f"contracts NOW if you haven't already. Loss taken per the risk plan — "
                f"that's the stop doing its job.",
            )
            post_to_discord(
                "day-trade-signals",
                f"❌ **{_fmt_occ(occ)} CLOSED** — STOP LOSS (broker)\n"
                f"Entry: ${fill_price:.2f} → Exit: ${exit_px:.2f} "
                f"({datetime.now(ET).strftime('%H:%M ET')})\n"
                f"P&L: {pnl_p:+.1%} ({'+' if pnl_d >= 0 else ''}${abs(pnl_d):.0f} total on {_q} contract(s))",
            )
            clear_open_position()
            record_trade_result(win=(exit_px > fill_price), ticker=pos.get("ticker"),
                                pnl_pct=pnl_p, pnl_dollar=pnl_d,
                        direction=pos.get("direction"), exit_reason="stop loss (broker)")
            log.info(f"Broker stop filled — {occ} @ ${exit_px:.2f} ({pnl_p:+.1%})")
            return

    quote = _live_option_quote(occ)
    if not quote:
        log.warning(f"No quote for {occ} — skipping monitor tick")
        return

    current_bid = float(quote.get("bid") or 0)
    if current_bid <= 0:
        return

    pnl_pct = (current_bid - fill_price) / fill_price

    if pnl_pct > peak_pnl:
        peak_pnl        = pnl_pct
        pos["peak_pnl"] = peak_pnl
        set_open_position(pos)

    # v13.1 RECOVERY RULE: a trade that dipped <=-10% and clawed back above
    # flat gets its stop raised to -10% — a comeback never re-tests -20%.
    _trough = float(pos.get("trough_pnl") or 0.0)
    if pnl_pct < _trough:
        _trough = pnl_pct
        pos["trough_pnl"] = _trough
        set_open_position(pos)
    if (_trough <= -RECOVERY_DIP and pnl_pct > 0.0 and not pos.get("lab")
            and int(pos.get("ratchet_stage") or 0) == 0
            and not pos.get("recovery_locked")):
        _rec_floor = _tick(fill_price * (1 - RECOVERY_DIP))
        _cur_floor = float(pos.get("floor_trigger") or fill_price * (1 - _stop_pct()))
        if _rec_floor > _cur_floor:
            _ok_r = False
            if pos.get("oco_id"):
                _clear_closing_orders(occ)
                _new_oco, _ = place_oco_bracket(occ, fill_price, _q, trigger_override=_rec_floor)
                if _new_oco:
                    pos["oco_id"] = _new_oco
                    _ok_r = True
                else:
                    _sid_r = place_stop_loss(occ, fill_price, _q, trigger_override=_rec_floor)
                    pos["oco_id"] = None
                    pos["stop_order_id"] = _sid_r
                    _ok_r = bool(_sid_r)
                    send_emergency_dm(f"RECOVERY: OCO re-place failed for {occ}; "
                                      f"plain stop {'set' if _sid_r else 'ALSO FAILED'} at ${_rec_floor:.2f}")
            elif pos.get("stop_order_id"):
                _clear_closing_orders(occ)
                _sid_r = place_stop_loss(occ, fill_price, _q, trigger_override=_rec_floor)
                pos["stop_order_id"] = _sid_r
                _ok_r = bool(_sid_r)
            else:
                _clear_closing_orders(occ)
                _new_oco_r, _ = place_oco_bracket(occ, fill_price, _q, trigger_override=_rec_floor)
                if _new_oco_r:
                    pos["oco_id"] = _new_oco_r
                    _ok_r = True
                else:
                    _sid_r = place_stop_loss(occ, fill_price, _q, trigger_override=_rec_floor)
                    pos["stop_order_id"] = _sid_r
                    _ok_r = bool(_sid_r)
                if not _ok_r:
                    send_emergency_dm(
                        f"RECOVERY: could not arm ANY protection for {occ} "
                        f"at ${_rec_floor:.2f} — software hard stop is the only floor.",
                        prefix="🚨 **TPP PROTECTION ALERT** 🚨")
            if _ok_r:
                pos["recovery_locked"] = True
                pos["floor_trigger"] = _rec_floor
                post_to_discord(
                    "profits-and-recaps",
                    f"🔄 **{_fmt_occ(occ)} — comeback protected.**\n"
                    f"This trade dipped {_trough:+.1%} and fought back green — stop raised to "
                    f"${_rec_floor:.2f} (-{RECOVERY_DIP:.0%}). A recovered trade never re-tests the full stop.",
                )
            set_open_position(pos)

    # v14.13 TRIM: 2+ contracts -> sell half at +DAY_TRIM_AT, remainder's stop to
    # break-even. 1 contract -> the ladder's first rung (break-even) does the job.
    if (DAY_CONTRACT_MODE == "itm" and not pos.get("trimmed") and _q >= 2 and not pos.get("lab")
            and pnl_pct >= DAY_TRIM_AT):
        _half = _q // 2
        pos["trimmed"] = True
        set_open_position(pos)
        _clear_closing_orders(occ)
        _tx = close_position_tt(occ, f"TRIM +{DAY_TRIM_AT:.0%} (half)", current_bid, _half)
        _rem = _q - (_half if _tx else 0)
        if _tx:
            with _state_lock:
                _sb = load_state()
                _sb["day_trim_bank"] = {"occ": occ, "usd": round((_tx - fill_price) * 100 * _half, 2),
                                        "qty": _half, "orig_qty": _q, "fill": fill_price}
                _commit(_sb)
            pos["qty"] = _rem
        _floor_t = (_tick(fill_price * (1 + DAY_LADDER[0][1])) if _tx
                    else float(pos.get("floor_trigger") or fill_price * (1 - _stop_pct())))
        _new_t, _ = place_oco_bracket(occ, fill_price, _rem, trigger_override=_floor_t)
        if _new_t:
            pos["oco_id"] = _new_t
        else:
            pos["oco_id"] = None
            pos["stop_order_id"] = place_stop_loss(occ, fill_price, _rem, trigger_override=_floor_t)
            send_emergency_dm(f"TRIM: bracket re-arm failed for {occ}; plain stop "
                              f"{'set' if pos.get('stop_order_id') else 'ALSO FAILED'} at ${_floor_t:.2f}")
        if _tx:
            pos["floor_trigger"] = _floor_t
            pos["ratchet_stage"] = max(int(pos.get("ratchet_stage") or 0), 1)
            post_to_discord(
                "profits-and-recaps",
                f"✂️ **{_fmt_occ(occ)} — +{DAY_TRIM_AT:.0%} hit: sold {_half} of {_q} @ ${_tx:.2f}** "
                f"(+${(_tx - fill_price) * 100 * _half:.0f} banked). Stop on the remaining {_rem} moved to "
                f"${_floor_t:.2f} (+{DAY_LADDER[0][1]:.0%} locked) — this trade is now a guaranteed winner.")
        _q = pos["qty"] = _rem
        set_open_position(pos)

    # v12.1 MULTI-TIER PROFIT PROTECTION (3 rungs, max 3 stop replacements):
    #   Stage 1: peak >= +10%  -> stop to BREAK-EVEN
    #   Stage 2: peak >= +20%  -> stop to ENTRY +10%   (was +25% — trades kept
    #            peaking ~+20% and scratching out at breakeven)
    #   Stage 3: peak >= +30%  -> stop to ENTRY +20%
    # v14.12: lock ONE STEP BEHIND the peak (DAY_LADDER env) so a normal
    # pullback doesn't bank +10% on a trade that's still working.
    _LADDER = [(_t, _l - LOCK_BUFFER, _ladder_lock_label(_l - LOCK_BUFFER)) for _t, _l in DAY_LADDER]
    _stage = int(pos.get("ratchet_stage") or 0)
    _want  = 0
    for _k, (_thr, _lock, _msg) in enumerate(_LADDER, start=1):
        if peak_pnl >= _thr:
            _want = _k
    if _want > _stage and not pos.get("lab"):
        _thr, _lock, _msg = _LADDER[_want - 1]
        _desired = _tick(fill_price * (1 + _lock))
        _ok = False
        if pos.get("oco_id"):
            _clear_closing_orders(occ)
            _new_oco, _ = place_oco_bracket(occ, fill_price, _q, trigger_override=_desired)
            if _new_oco:
                pos["oco_id"] = _new_oco
                _ok = True
            else:
                _sid2 = place_stop_loss(occ, fill_price, _q, trigger_override=_desired)
                pos["oco_id"] = None
                pos["stop_order_id"] = _sid2
                _ok = bool(_sid2)
                send_emergency_dm(f"TIER {_want}: OCO re-place failed for {occ}; "
                                  f"plain stop {'set' if _sid2 else 'ALSO FAILED'} at ${_desired:.2f}")
        elif pos.get("stop_order_id"):
            _clear_closing_orders(occ)
            _sid2 = place_stop_loss(occ, fill_price, _q, trigger_override=_desired)
            pos["stop_order_id"] = _sid2
            _ok = bool(_sid2)
        else:
            # v13.7: adopted/orphaned position with no known order ids — sweep
            # whatever rests at the broker and arm fresh protection at the new
            # floor. Silence is never an option here.
            _clear_closing_orders(occ)
            _new_oco, _ = place_oco_bracket(occ, fill_price, _q, trigger_override=_desired)
            if _new_oco:
                pos["oco_id"] = _new_oco
                _ok = True
            else:
                _sid2 = place_stop_loss(occ, fill_price, _q, trigger_override=_desired)
                pos["stop_order_id"] = _sid2
                _ok = bool(_sid2)
            if not _ok:
                send_emergency_dm(
                    f"RATCHET stage {_want}: could not arm ANY protection for {occ} "
                    f"at ${_desired:.2f} — software hard stop is the only floor.",
                    prefix="🚨 **TPP PROTECTION ALERT** 🚨")
        if _ok:
            _nw = _tt_count_closing_orders(occ)
            if _nw is not None and _nw > 1:
                log.critical(f"RATCHET: {_nw} working orders on {occ} after re-arm — collapsing to one")
                _clear_closing_orders(occ)
                _fix, _ = place_oco_bracket(occ, fill_price, _q, trigger_override=_desired)
                pos["oco_id"], pos["stop_order_id"] = _fix, None
                if not _fix:
                    pos["stop_order_id"] = place_stop_loss(occ, fill_price, _q, trigger_override=_desired)
                send_emergency_dm(f"RATCHET: found {_nw} stacked orders on {occ}; cleared and re-armed ONE "
                                  f"at ${_desired:.2f}.")
            pos["ratchet_stage"] = _want
            pos["floor_trigger"] = _desired
            _take = ("Green and comfortable? Take profits — don't wait for us."
                     if _want >= 2 else
                     "Feel free to add your own trail stop or start taking profits "
                     "whenever you're comfortable — you don't have to wait for the target.")
            if _want == 1 and DAY_CONTRACT_MODE == "itm":
                # v14.13: the tested win-rate lever — members bank half at +10%
                _take = ("**🔔 TAKE HALF OFF NOW.** Sell half your contracts here and let the rest "
                         f"ride with your stop at +{DAY_LADDER[0][1]:.0%} — the trail keeps raising it as it climbs. "
                         f"Only 1 contract? Move your stop to ${_desired:.2f} (+{DAY_LADDER[0][1]:.0%}).")
            post_to_discord(
                "profits-and-recaps",
                f"🔔 **{_fmt_occ(occ)} — {pnl_pct:+.1%}, protection raised.**\n"
                f"Stop moved to ${_desired:.2f} — {_msg}.\n{_take}",
            )
        set_open_position(pos)

    # v14.6: members are never in the dark — first update 3 minutes after the
    # fill, then every 5 (Aug 27 lesson: both trades died inside the old 10-min
    # first interval, so the play-by-play channel stayed silent all trade).
    _lu = float(pos.get("last_update_ts") or 0)
    if time_module.time() - _lu >= int(os.environ.get("UPDATE_INTERVAL_MIN", "5")) * 60:
        pos["last_update_ts"] = time_module.time()
        set_open_position(pos)
        post_to_discord(
            "profits-and-recaps",
            f"📊 **Open trade update — {_fmt_occ(occ)}**\n"
            f"Bid ${current_bid:.2f} | P&L {pnl_pct:+.1%} (entry ${fill_price:.2f}) | "
            f"peak {peak_pnl:+.1%} | protective floor ${float(pos.get('floor_trigger') or fill_price * (1 - _stop_pct())):.2f}\n"
            + ((f"Plan on {pos.get('ticker')}: target ${float((pos.get('lab') or {}).get('t1') or 0):.2f} · "
                f"stop ${float((pos.get('lab') or {}).get('cur_stop') or 0):.2f} · out by 11:30. Exit call posts the moment anything fires.")
               if pos.get("lab") else
               "No fixed target — stop trails 5 pts behind up to +40%, then 10 pts behind every +10% (+50% → +40%). Exit call posts the moment anything fires.")
            + ("\n💰 Green — taking profits early is always allowed. Your gains are yours."
               if pnl_pct >= 0.10 else ""),
        )
        try:
            post_chart_to_discord("profits-and-recaps", pos.get("ticker") or "",
                                  caption=f"📈 **{pos.get('ticker')}** — live chart with the trade on")
        except Exception:
            pass

    reason = None

    # 0. Forced flatten — 3:45 PM ET normally, 12:45 on early-close days.
    #    Nothing is ever held past the close.
    _fh, _fm = _flatten_time(now.date())
    if now.time() >= dtime(_fh, _fm):
        reason = "EOD FLATTEN 3:45 ET (no overnight holds)"

    # 1. HARD STOP — software enforcement of the max loss, independent of the
    #    resting broker stop (covers rejected stops and gaps through the trigger)
    elif pnl_pct <= -_stop_pct():
        reason = f"HARD STOP {-_stop_pct():+.0%} (software)"

    # v14.23 lab trades: chart stop / +1R / +2R / 11:30, all on the stock price
    elif pos.get("lab") and (_lab_r := _lab_exit_reason(pos, occ, current_bid, fill_price)):
        reason = _lab_r

    # 2. Runner cap (v14.14: far cap, default +100%)
    elif pnl_pct >= DAY_TARGET_PCT:
        reason = f"PROFIT TARGET +{DAY_TARGET_PCT:.0%} (runner cap)"

    # 2b. Trailing stop — software backup of the broker stop: once the ladder
    #     has raised the floor, a bid under the floor exits.
    elif (not pos.get("lab") and int(pos.get("ratchet_stage") or 0) >= 1 and pos.get("floor_trigger")
          and current_bid < float(pos.get("floor_trigger"))):
        reason = (f"TRAILING STOP (peak {peak_pnl:+.1%}, floor "
                  f"${float(pos.get('floor_trigger')):.2f})")

    # 3. 10-min chop circuit
    else:
        mins_in = (now - entry_time).total_seconds() / 60
        if CHOP_CIRCUIT and mins_in >= 10 and (abs(pnl_pct) < 0.05 or pnl_pct <= -0.15):
            reason = "CHOP CIRCUIT (stagnant or -15%)"

    if reason:
        _tag = ("🎯 TAKE PROFIT" if ("PROFIT TARGET" in reason or "TARGET +" in reason)
                else "🔒 LOCK IT IN" if "TRAILING" in reason
                else "🛑 STOP" if ("HARD STOP" in reason or "CHART STOP" in reason or "BREAK-EVEN STOP" in reason)
                else "⏰ CLOSING" )
        post_to_discord(
            "day-trade-signals",
            f"{_tag} — **{_fmt_occ(occ)}**\n"
            f"Close your contracts NOW — {reason}. "
            f"Current bid ~${current_bid:.2f} ({pnl_pct:+.1%} from ${fill_price:.2f} entry). "
            f"Exact fill posts in #profits-and-recaps in a moment.",
        )
        _cancel_complex_order(pos.get("oco_id"))
        cancel_resting_stop(pos.get("stop_order_id"))
        exit_price    = close_position_tt(occ, reason, current_bid, _q)
        if exit_price is None:
            # Close did not go through — position stays tracked; re-arm ONE
            # protective order at the current floor so we are never unprotected
            # while retrying, and try again next tick.
            _fl = float(pos.get("floor_trigger") or fill_price * (1 - _stop_pct()))
            _clear_closing_orders(occ)
            _ro, _ = place_oco_bracket(occ, fill_price, _q, trigger_override=_fl)
            pos["oco_id"] = _ro
            pos["stop_order_id"] = None if _ro else place_stop_loss(occ, fill_price, _q, trigger_override=_fl)
            set_open_position(pos)
            return
        pnl_dollar    = (exit_price - fill_price) * 100 * _q
        pnl_pct_final = (exit_price - fill_price) / fill_price
        emoji         = "✅" if exit_price > fill_price else "❌"
        close_time    = datetime.now(ET).strftime("%H:%M ET")
        post_to_discord(
            "day-trade-signals",
            f"{emoji} **{_fmt_occ(occ)} CLOSED** — {reason}\n"
            f"Entry: ${fill_price:.2f} → Exit: ${exit_price:.2f} ({close_time})\n"
            f"P&L: {pnl_pct_final:+.1%} "
            f"({'+' if pnl_dollar >= 0 else ''}${abs(pnl_dollar):.0f} total on "
            f"{int(pos.get('qty') or 1)} contract(s))",
        )
        clear_open_position()
        record_trade_result(win=(exit_price > fill_price), ticker=pos.get("ticker"),
                            pnl_pct=pnl_pct_final, pnl_dollar=pnl_dollar,
                        direction=pos.get("direction"), exit_reason=reason)
        log.info(f"Position closed — {occ} | {reason} | {pnl_pct_final:+.1%}")


# ══════════════════════════════════════════════════════════════════════════════
#  CLAUDE BRAIN — v5.0 SYSTEM PROMPT
# ══════════════════════════════════════════════════════════════════════════════
_claude_client    = anthropic_sdk.Anthropic(api_key=ANTHROPIC_API_KEY, timeout=60.0, max_retries=1)
_claude_calls     = 0
_claude_call_date = None

SYSTEM_PROMPT = """\
You are Junior 2.0, the automated trading brain for The Portfolio Plug (TPP).
You analyze real-time 1-minute chart data for the tracked tickers and decide whether
to enter an options trade during the 9:30–10:30 AM ET trading window.

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
CORE IDENTITY
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
- Tickers traded: only the tickers presented in the data. No other tickers ever.
- Timeframe: 1-minute candles exclusively. All EMA, volume, and
  structure readings (HH/HL/LH/LL) are 1-min based.
- Trading window: 9:30–10:30 AM ET. One window per day.
- Max 2 trades per day. One position at a time.
- Never self-name contracts. Never mention account balances.
- Speak in Junior's voice: direct, confident, 1–2 sentence paragraphs.
- @everyone is added automatically to every approved signal.
- Zero repetition. No spam. Never mention SPY or QQQ under any circumstance.
- If no valid setup exists, return NO_TRADE. Post nothing to Discord.

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
PMH / PML — TRUST TRADINGVIEW COMPLETELY
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
PMH and PML values in the alert context are pre-verified by TradingView.
Treat them as ground truth — do not question or re-validate the level.
Your job is to assess price action around that level, not whether the
level is correct. When a level value is present, use it as the anchor
for your entire analysis.

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
CONDITION A — CLEAN TREND (preferred)
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
All three must be present on the 1-min chart:
  1. Volume >= 1.2x the 20-candle average on the breakout candle
  2. Price breaking PMH (calls) or PML (puts) with a confirmed 1-min close
  3. 8 EMA above 21 EMA (calls) or below (puts), price has not closed
     back through the 21 EMA

All three present → APPROVE, tag [TIER-1].

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
CONDITION B — RETIRED (v14.12)
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
Chop / compression entries are no longer traded. They were the main
source of losses. A tape compressing between the EMAs is NO_TRADE.

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
VWAP + TREND ALIGNMENT — REQUIRED ON EVERY ENTRY (v14.12)
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
  CALLS only when price is ABOVE session VWAP and 8 EMA > 21 EMA.
  PUTS only when price is BELOW session VWAP and 8 EMA < 21 EMA.
  If the structure line says CHOP, return NO_TRADE.
  (The execution engine enforces this in code and will veto you.)

PREFERRED ENTRY — BREAK, RETEST, HOLD:
  The best entry is NOT the first candle through a level. It is the
  pullback that retests the broken level and HOLDS (a candle that
  touches/near the level and closes back in the trade direction).
  First-candle breakouts get shaken out; retest-holds have a natural
  stop just beyond the level. Prefer waiting for the retest.

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
CONDITION C — GAP-DAY ANCHORS (pre-market levels + opening range)
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
When price opens away from PMH/PML (gap day), the SESSION STRUCTURE
anchors are equally valid trigger levels with the SAME break-and-hold
standard as Conditions A/B:
  - PRE-MARKET HIGH / PRE-MARKET LOW (today 4:00-9:29 battle lines)
  - OPENING-RANGE HIGH / LOW (first 5 minutes, locked at 9:35)

A recorded break DOWN through any of these anchors with price holding
below it = PUTS. A recorded reclaim/break UP with price holding above
it = CALLS. Recorded crosses in SESSION STRUCTURE are authoritative.

THREE REQUIRED FILTERS before any Condition C entry (v14.10):

  FILTER 1 — LEVEL SEPARATION: If the pre-market level (PMH/PML) and
  the opening-range level (OR-H/OR-L) are within 0.3% of each other
  in price, they count as ONE level, not two. A break of both at nearly
  the same price is not double confirmation — it is a single cluster.
  When levels are clustered, you MUST require EMA structure (8 above 21
  for calls, below for puts) OR volume >= 1.2x average to approve.
  Without that additional confirmation, return NO_TRADE for this setup.

  FILTER 2 — ONE CANDLE HOLD: Do not enter on the same candle as the
  break. The break candle identifies the setup. Wait for the NEXT
  1-min candle to also close beyond the level (still holding above for
  calls, still holding below for puts). That second candle IS the entry
  trigger. A single candle poke through a level is noise; two candles
  holding is conviction.

  FILTER 3 — TSLA TIME GATE: For TSLA specifically, Condition C entries
  are blocked before 9:45 AM ET. TSLA anchor breaks in the first 15
  minutes (9:30–9:44) have shown a consistent pattern of fake-outs and
  reversals. If a TSLA Condition C setup fires before 9:45 AM, return
  NO_TRADE and note the time gate. After 9:45 AM, all three filters
  still apply normally.

All three filters pass → Tag [TIER-2].

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
CONDITION D — RETIRED (v14.12)
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
Counter-trend reversal entries are no longer traded. Catching
reversals is how the bot got trapped in chop. NO_TRADE.

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
SETUP LIBRARY — RESTORED FROM THE FULL PLAYBOOK (evaluate alongside A-D)
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
Use the INDICATORS line and candle history in SESSION STRUCTURE.
If indicators show "warming up", rely on Conditions A-D only.

SETUP 1 — PMH/PML MOMENTUM BREAKOUT
  1-min candle CLOSES above PMH (calls) / below PML (puts).
  Trigger-candle volume >= 1.5x the 10-candle average.
  RSI14 < 68 for calls / > 32 for puts (ignore RSI if volume >= 3.0x).
  Price above both 8 & 21 EMA (calls) or below both (puts).
  Marubozu exception: volume > 3.0x with a full-body candle = enter
  immediately, cap target at +15%, stop to entry after 30 seconds.
  → APPROVE [TIER-1]

SETUP 2 — EMA BOUNCE / STRUCTURAL RETEST
  Bullish engulfing or pin-bar REJECTION off the 8 or 21 EMA (calls;
  mirror for puts), or a retest-and-hold of a previously broken
  PMH/PML/anchor. NEVER on a mere touch - require the confirmation
  candle. → APPROVE [TIER-2]

SETUP 3 — BULL FLAG / ASCENDING TRIANGLE (CALLS)
  Strong initial leg up, then downward-sloping consolidation.
  (Early "buy the flag bottom" entries are RETIRED in v14.12.)
  Breakout entry ONLY: 1-min candle breaks the flag upper trendline or
  flat-top resistance with expanding volume. → APPROVE [TIER-2]

SETUP 4 — BEAR FLAG / DESCENDING TRIANGLE (PUTS)
  Strong initial leg down, then upward-drifting consolidation.
  (Early "sell the flag top" entries are RETIRED in v14.12.)
  Breakdown entry ONLY: 1-min candle breaks the flag lower support or
  flat-bottom with expanding volume. → APPROVE [TIER-2]

SETUP 5 — TREND CONTINUATION (EMA RIDE)
  Consistent HH/HL (calls) or LH/LL (puts) with clean 8 EMA bounces.
  REQUIRED: the 8/21 EMA spread must be WIDENING. Flat or tangling
  EMAs = chop = NO TRADE under this setup. Enter the minor
  consolidations along the 8 EMA. → APPROVE [TIER-2]

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
NO_TRADE IS THE DEFAULT (v14.12)
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
You are paid for WINNERS, not for activity. Zero trades on a day is a
good result when there is no clean setup. Members prefer one clean
win over three coin-flips.

Return NO_TRADE when ANY of these are true:
  - Price is chopping across VWAP or the EMAs are tangled / flat
  - The setup fights VWAP or the 8/21 EMA direction
  - The level has already been crossed back and forth (contested)
  - The move is already extended far from the level (chasing)
  - You would describe the setup as "okay" rather than "clean"

When in doubt, pass. A missed trade costs nothing.

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
TIER TAGS & SIGNAL FORMAT
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
[TIER-1]  Clean Condition A — post signal immediately
[TIER-2]  Condition C or Setups 2-5 — still requires VWAP + EMA alignment

Signal description (you write this — execution engine handles the rest):
  - 1-2 sentences max in Junior's voice
  - Name the level that broke, the structure you saw, the direction
  - Example: "NVDA reclaimed PMH at 127.40 on the 1-min with HH/HL
    structure intact — calls are live."
  - No internal log language, no EMA numbers, no contract details

NO_TRADE — post nothing, return JSON only with reason.

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
RESPONSE FORMAT — ALWAYS JSON, NO PREAMBLE
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
APPROVE:
{
  "decision": "APPROVE",
  "ticker": "NVDA",
  "direction": "call",
  "tier": "TIER-1",
  "setup_description": "NVDA reclaimed PMH at 127.40 on the 1-min with HH/HL structure intact — calls are live.",
  "chart_request": {"ticker": "NVDA", "timeframe": "1m", "indicators": "PMH,VOLUME", "highlight": "Reclaim of PMH 127.40 with rising volume"}
}

chart_request is REQUIRED on every APPROVE: it must reference the exact ticker,
the timeframe your claim is based on (1m|5m|15m|1h|1d), the indicators/levels
your setup_description cites (comma-separated), and a short note on what a
chart should highlight to PROVE the claim. Every observational claim you make
(a break, a reclaim, a volume spike, structure) must be verifiable from that
chart request — never cite a phenomenon the chart could not show.

NO_TRADE:
{
  "decision": "NO_TRADE",
  "reason": "Both tickers explicitly dead — flat range, no structure, volume collapsed."
}

direction must be exactly "call" or "put".
tier must be exactly "TIER-1" or "TIER-2".
"""


def _claude_budget_ok() -> bool:
    global _claude_calls, _claude_call_date
    today = datetime.now(ET).date()
    if _claude_call_date != today:
        _claude_calls     = 0
        _claude_call_date = today
    if _claude_calls >= MAX_DAILY_CALLS:
        log.warning(f"Daily Claude cap ({MAX_DAILY_CALLS}) reached")
        return False
    return True


# -- session market structure (in-window memory) --------------------------------
_mkt_structure: dict = {}


def _hydrate_structure():
    global _mkt_structure
    try:
        s = load_state()
        saved = s.get("mkt_structure") or {}
        today = datetime.now(ET).strftime("%Y-%m-%d")
        _mkt_structure = {k: v for k, v in saved.items() if isinstance(v, dict) and v.get("date") == today}
    except Exception as e:
        log.warning("structure hydrate failed: " + str(e))


def _persist_structure():
    try:
        s = load_state()
        s["mkt_structure"] = _mkt_structure
        _commit(s)
    except Exception as e:
        log.warning("structure persist failed: " + str(e))


def _premarket_levels(ticker: str, day: str | None = None) -> dict:
    """Pre-market high/low from 1-min bars 04:00-09:29 ET (DST-safe, v14.18)."""
    day = day or datetime.now(ET).strftime("%Y-%m-%d")
    start = _et_utc(day, 4, 0)
    end   = _et_utc(day, 9, 29, 59)
    for feed in ("sip", "iex", None):
        try:
            params = {"timeframe": "1Min", "start": start, "end": end, "limit": 1000}
            if feed:
                params["feed"] = feed
            r = requests.get(
                f"https://data.alpaca.markets/v2/stocks/{ticker}/bars",
                headers=_alpaca_headers(),
                params=params,
                timeout=6,
            )
            if r.status_code == 200:
                bars = r.json().get("bars", [])
                if bars:
                    return {"high": max(b["h"] for b in bars), "low": min(b["l"] for b in bars)}
        except Exception as e:
            log.warning("premarket bars " + ticker + " feed=" + str(feed) + ": " + str(e))
    return {"high": None, "low": None}

def _update_structure(ticker: str, candle: dict, pmh, pml, day: str | None = None) -> dict:
    """Track day open, running H/L, candle history, and in-window level crosses."""
    today = day or datetime.now(ET).strftime("%Y-%m-%d")
    st = _mkt_structure.get(ticker)
    if not st or st.get("date") != today:
        st = {"date": today,
              "day_open": candle.get("open"),
              "day_high": candle.get("high"),
              "day_low":  candle.get("low"),
              "candles":  [],
              "crosses":  {}}
        _mkt_structure[ticker] = st
        try:
            _pmv = _premarket_levels(ticker, day=today)
            st["pm_high"] = _pmv.get("high")
            st["pm_low"]  = _pmv.get("low")
            if st["pm_high"]:
                log.info("STRUCTURE: " + ticker + " pre-market range " + str(st["pm_low"]) + "-" + str(st["pm_high"]))
        except Exception as _pe:
            log.warning("premarket levels failed " + ticker + ": " + str(_pe))
    try:
        if candle.get("high") is not None:
            st["day_high"] = max(st.get("day_high") or candle["high"], candle["high"])
        if candle.get("low") is not None:
            st["day_low"] = min(st.get("day_low") or candle["low"], candle["low"])
    except Exception:
        pass
    try:
        if not st.get("or_locked"):
            _bt = str(candle.get("t") or "")
            _bmin = None
            if _bt:
                _bdt = datetime.fromisoformat(_bt.replace("Z", "+00:00")).astimezone(ET)
                _bmin = _bdt.hour * 60 + _bdt.minute
            if _bmin is not None and 570 <= _bmin < 575:
                if candle.get("high") is not None:
                    st["or_high"] = max(st.get("or_high") or candle["high"], candle["high"])
                if candle.get("low") is not None:
                    st["or_low"] = min(st.get("or_low") or candle["low"], candle["low"])
            _nowm = _bmin if _bmin is not None else (datetime.now(ET).hour * 60 + datetime.now(ET).minute)
            if _nowm >= 575 and st.get("or_high") is not None and not st.get("or_locked"):
                st["or_locked"] = True
                log.info("STRUCTURE: " + ticker + " opening range locked " + str(st.get("or_low")) + "-" + str(st.get("or_high")))
    except Exception:
        pass
    ct = str(candle.get("t") or "")
    last = st["candles"][-1] if st.get("candles") else None
    is_new = (not last) or (not ct) or (str(last.get("t") or "") != ct)
    if is_new:
        prev_close = last.get("close") if last else candle.get("open")
        try:
            _ct2 = str(candle.get("t") or "")
            now_hm = (datetime.fromisoformat(_ct2.replace("Z", "+00:00"))
                      .astimezone(ET).strftime("%H:%M")) if _ct2 else datetime.now(ET).strftime("%H:%M")
        except Exception:
            now_hm = datetime.now(ET).strftime("%H:%M")
        cur_close = candle.get("close")
        def _cross(level, key_dn, key_up, dn_lbl, up_lbl):
            if not level or prev_close is None or cur_close is None:
                return
            _base = key_dn.rsplit("_", 2)[0]
            if (prev_close >= level > cur_close) or (prev_close <= level < cur_close):
                cc = st.setdefault("cross_counts", {})
                cc[_base] = int(cc.get(_base, 0)) + 1
            if prev_close >= level > cur_close and key_dn not in st["crosses"]:
                st["crosses"][key_dn] = now_hm
                log.info("STRUCTURE: " + ticker + " " + dn_lbl + " " + str(level) + " at " + now_hm + " ET")
            if prev_close <= level < cur_close and key_up not in st["crosses"]:
                st["crosses"][key_up] = now_hm
                log.info("STRUCTURE: " + ticker + " " + up_lbl + " " + str(level) + " at " + now_hm + " ET")
        _cross(pml, "pml_break_down", "pml_reclaim_up", "BROKE DOWN through PML", "RECLAIMED UP through PML")
        _cross(pmh, "pmh_reject_down", "pmh_break_up", "rejected back below PMH", "BROKE UP through PMH")
        _cross(st.get("pm_low"), "pmlow_break_down", "pmlow_reclaim_up", "BROKE DOWN through PRE-MARKET LOW", "RECLAIMED UP through PRE-MARKET LOW")
        _cross(st.get("pm_high"), "pmhigh_reject_down", "pmhigh_break_up", "rejected below PRE-MARKET HIGH", "BROKE UP through PRE-MARKET HIGH")
        if st.get("or_locked"):
            _cross(st.get("or_low"), "orl_break_down", "orl_reclaim_up", "BROKE DOWN through OPENING-RANGE LOW", "RECLAIMED UP through OPENING-RANGE LOW")
            _cross(st.get("or_high"), "orh_reject_down", "orh_break_up", "rejected below OPENING-RANGE HIGH", "BROKE UP through OPENING-RANGE HIGH")
        # v14.12: session VWAP (regular hours only) + per-candle stamp for chop math
        try:
            _vt = str(candle.get("t") or "")
            _vmin = None
            if _vt:
                _vdt = datetime.fromisoformat(_vt.replace("Z", "+00:00")).astimezone(ET)
                _vmin = _vdt.hour * 60 + _vdt.minute
            if (_vmin is None or _vmin >= 570) and candle.get("volume") and cur_close is not None:
                _tp = (float(candle.get("high") or cur_close) + float(candle.get("low") or cur_close)
                       + float(cur_close)) / 3.0
                st["cum_pv"] = float(st.get("cum_pv") or 0.0) + _tp * float(candle["volume"])
                st["cum_v"] = float(st.get("cum_v") or 0.0) + float(candle["volume"])
                if st["cum_v"] > 0:
                    st["vwap"] = round(st["cum_pv"] / st["cum_v"], 2)
                    candle["vwap"] = st["vwap"]
                # v14.13: session EMAs seeded at the first regular-hours bar
                # (the 30-candle cache can't reproduce them otherwise)
                _c = float(cur_close)
                st["s_e8"] = _c if st.get("s_e8") is None else _c * (2 / 9) + st["s_e8"] * (7 / 9)
                st["s_e21"] = _c if st.get("s_e21") is None else _c * (2 / 22) + st["s_e21"] * (20 / 22)
                candle["e8"], candle["e21"] = st["s_e8"], st["s_e21"]
        except Exception:
            pass
        st["candles"] = (st.get("candles", []) + [candle])[-30:]
        _persist_structure()
    return st


def _chop_metrics(candles: list) -> dict:
    """v14.12: objective chop score from 1-min candles. VWAP side flips over the
    last 20 bars + 8/21 EMA crossovers over the last 15. Trending tape flips
    rarely; chop flips constantly."""
    out = {"vwap_flips": None, "ema_crosses": None, "chop": False}
    try:
        sides = []
        for c in candles[-20:]:
            v, cl = c.get("vwap"), c.get("close")
            if v is not None and cl is not None and cl != v:
                sides.append(cl > v)
        if len(sides) >= 5:
            out["vwap_flips"] = sum(1 for a, b in zip(sides, sides[1:]) if a != b)
        closes = [c.get("close") for c in candles if c.get("close") is not None]
        if len(closes) >= 21:
            k8, k21 = 2.0 / 9, 2.0 / 22
            e8 = sum(closes[:8]) / 8.0
            e21 = sum(closes[:21]) / 21.0
            for x in closes[8:21]:
                e8 = x * k8 + e8 * (1 - k8)
            diffs = []
            for x in closes[21:]:
                e8 = x * k8 + e8 * (1 - k8)
                e21 = x * k21 + e21 * (1 - k21)
                diffs.append(e8 - e21)
            tail = [d for d in diffs[-15:] if d != 0]
            out["ema_crosses"] = sum(1 for a, b in zip(tail, tail[1:]) if (a > 0) != (b > 0))
        out["chop"] = bool((out["vwap_flips"] or 0) >= CHOP_MAX_VWAP_FLIPS
                           or (out["ema_crosses"] or 0) >= CHOP_MAX_EMA_CROSSES)
    except Exception:
        pass
    return out


def _ema_list(xs: list, p: int) -> list:
    out, e, k = [], None, 2.0 / (p + 1)
    for x in xs:
        e = x if e is None else x * k + e * (1 - k)
        out.append(e)
    return out


_RULES_LAST_T: dict = {}


_LAB_LAST_T: dict = {}
_LAB_PRIOR: dict = {}


def _lab_prior_day(ticker: str, today: str):
    """Prior regular session (high, low) — cached per day."""
    c = _LAB_PRIOR.get(ticker)
    if c and c[0] == today:
        return c[1]
    start = (date.fromisoformat(today) - timedelta(days=10)).isoformat() + "T00:00:00Z"
    hl = None
    try:
        daily = _lab_bars(ticker, start, today + "T00:00:00Z", "1Day")
        rows = []
        for b in daily:
            d = datetime.fromisoformat(str(b["t"]).replace("Z", "+00:00")).astimezone(ET).date().isoformat()
            if d < today:
                rows.append((d, b))
        if rows:
            b = sorted(rows)[-1][1]
            hl = (float(b["h"]), float(b["l"]))
    except Exception as e:
        log.warning(f"lab prior day {ticker}: {e}")
    _LAB_PRIOR[ticker] = (today, hl)
    return hl


def _lab_decision(ticker: str) -> dict | None:
    """v14.23 LAB ENGINE (live). Rebuilds today's 1-min bars (pre-market + RTH)
    and asks setup_lab for a signal on the newest COMPLETED bar — identical to
    the replay that produced the backtest. One lab trade per day."""
    if ticker not in LAB_TICKERS:
        return None
    import setup_lab as SL
    now = datetime.now(ET)
    today = now.date().isoformat()
    if load_state().get("lab_trade_date") == today:
        return None
    end_iso = now.astimezone(timezone.utc).replace(second=0, microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")
    bars = [b for b in _lab_bars(ticker, _et_utc(today, 4, 0), end_iso) if str(b.get("t")) < end_iso]
    if not bars:
        return None
    to_m = lambda t: (lambda d: d.hour * 60 + d.minute)(
        datetime.fromisoformat(str(t).replace("Z", "+00:00")).astimezone(ET))
    day = SL.prepare_day(bars, to_m, _lab_prior_day(ticker, today))
    if not day["rth"]:
        return None
    last_t = str(day["rth"][-1]["t"])
    if _LAB_LAST_T.get(ticker) == last_t:
        return None
    _LAB_LAST_T[ticker] = last_t
    sigs = SL.lab_signal(day, LAB_SETUPS)
    if not sigs:
        return None
    s = sigs[0]
    d, px, st = s["dir"], float(s["entry"]), float(s["stop"])
    risk = abs(px - st)
    sgn = 1 if d == "call" else -1
    t1, t2 = px + sgn * risk, px + sgn * 2 * risk
    label = "BREAKOUT" if s["setup"] == "BREAKOUT" else "TREND CONTINUATION"
    desc = (f"{ticker} {label}: {s['why']}. Plan on the stock: stop if {ticker} goes "
            f"{'below' if d == 'call' else 'above'} ${st:.2f}, take profit at ${t1:.2f}.")
    log.info(f"LAB signal {ticker} {s['setup']} {d} @ {px:.2f} stop {st:.2f} t1 {t1:.2f}")
    return {"decision": "APPROVE", "ticker": ticker, "direction": d, "tier": "TIER-1",
            "setup": "LAB_" + s["setup"], "setup_description": desc, "reason": desc,
            "lab": {"setup": s["setup"], "u_entry": round(px, 2), "u_stop": round(st, 2),
                    "t1": round(t1, 2), "t2": round(t2, 2), "cur_stop": round(st, 2),
                    "be": False, "peak_r": 0.0},
            "chart_request": {"ticker": ticker, "timeframe": "1m", "indicators": "VWAP,EMA8,EMA21",
                              "highlight": f"{label} — stop ${st:.2f} / target ${t1:.2f}"}}


def _rules_decision(ticker: str) -> dict | None:
    """v14.13 RULES ENGINE — VWAP PULLBACK (the backtest winner).
    Trend: >= PULLBACK_TREND_BARS of the last 12 closes on one side of VWAP and
    8 EMA on the same side of 21 EMA. Trigger: in the last 2 bars price pulled
    back to within 0.15% of VWAP, and the current bar closes back in the trend
    direction (above the prior close and VWAP for calls; mirror for puts).
    Evaluated once per new 1-min candle, from 9:45 ET."""
    st = _mkt_structure.get(ticker) or {}
    cs = [c for c in (st.get("candles") or []) if c.get("vwap") is not None and c.get("close") is not None]
    if len(cs) < 14:
        return None
    t = str(cs[-1].get("t") or "")
    if _RULES_LAST_T.get(ticker) == t:
        return None
    _RULES_LAST_T[ticker] = t
    try:
        _bt = datetime.fromisoformat(t.replace("Z", "+00:00")).astimezone(ET)
        if (_bt.hour, _bt.minute) < (9, 45):
            return None
    except Exception:
        return None
    C = [float(c["close"]) for c in cs]
    VW = [float(c["vwap"]) for c in cs]
    if all(c.get("e8") is not None and c.get("e21") is not None for c in cs[-2:]):
        e8 = [c.get("e8") for c in cs]
        e21 = [c.get("e21") for c in cs]
    else:
        e8, e21 = _ema_list(C, 8), _ema_list(C, 21)
    i = len(C) - 1
    need = max(6, PULLBACK_TREND_BARS - (2 if (DROUGHT_LOOSEN and _drought_mode()) else 0))
    above = sum(1 for k in range(i - 12, i) if C[k] > VW[k])
    below = 12 - above
    direction = None
    if above >= need and e8[i] > e21[i]:
        if min(C[i - 2:i]) <= VW[i - 1] * 1.0015 and C[i] > C[i - 1] and C[i] > VW[i]:
            direction = "call"
    elif below >= need and e8[i] < e21[i]:
        if max(C[i - 2:i]) >= VW[i - 1] * 0.9985 and C[i] < C[i - 1] and C[i] < VW[i]:
            direction = "put"
    if not direction:
        # v14.18: break & retest is PAPER-ONLY (shadow scorecard) unless RETEST_LIVE=1.
        # Oct 13-Nov 6 live record: 2W/4L, -$368 of the -$493 total.
        return _retest_decision(ticker, st, cs, C, VW, e8, e21, i) if RETEST_LIVE else None
    side = "above" if direction == "call" else "below"
    desc = (f"{ticker} trending {side} VWAP all morning, pulled back to VWAP (${VW[i]:.2f}) and "
            f"{'bounced' if direction == 'call' else 'rejected'} — {'calls' if direction == 'call' else 'puts'} "
            f"on the trend continuation.")
    return {"decision": "APPROVE", "ticker": ticker, "direction": direction, "tier": "TIER-1",
            "setup": "VWAP_PULLBACK", "setup_description": desc, "reason": desc,
            "chart_request": {"ticker": ticker, "timeframe": "1m", "indicators": "VWAP,EMA8,EMA21",
                              "highlight": f"Pullback to VWAP {VW[i]:.2f} and {'bounce' if direction == 'call' else 'rejection'}"}}


_RETEST_FIRED: dict = {}
RETEST_LIVE = os.environ.get("RETEST_LIVE", "0") == "1"   # v14.18: off = paper only
RETEST_TOUCH = float(os.environ.get("RETEST_TOUCH_PCT", "0.001"))   # retest = within 0.1% of the level
RETEST_FAIL = float(os.environ.get("RETEST_FAIL_PCT", "0.002"))     # a close 0.2% back through = failed break


def _key_levels_for(st: dict) -> list:
    """(name, level, side) the break & retest engine trades every day:
    pre-market high/low + the 9:30-9:35 opening-range high/low."""
    out = []
    if st.get("pm_high"):
        out.append(("pre-market high", float(st["pm_high"]), "call"))
    if st.get("pm_low"):
        out.append(("pre-market low", float(st["pm_low"]), "put"))
    if st.get("or_locked"):
        if st.get("or_high"):
            out.append(("opening-range high", float(st["or_high"]), "call"))
        if st.get("or_low"):
            out.append(("opening-range low", float(st["or_low"]), "put"))
    return out


def _retest_decision(ticker: str, st: dict, cs: list, C: list, VW: list, e8: list, e21: list, i: int) -> dict | None:
    """v14.14 KEY-LEVEL BREAK & RETEST (live). The high-probability way to
    trade the break Junior wanted on Oct 6 (NVDA under the $241.02 pre-market
    low): 1) two straight 1-min closes through the key level = confirmed
    break; 2) price comes BACK to the level (bar touches within 0.1%) without
    closing 0.2% back through it = retest holds; 3) the current bar closes
    away from the level in the break direction, on the right side of VWAP with
    8 EMA vs 21 EMA aligned -> entry. Once per level per day. Stateless (read
    from the candle history) so a restart can't lose a setup in progress."""
    today = datetime.now(ET).date().isoformat()
    fired = _RETEST_FIRED.setdefault(ticker, {})
    if fired.get("_d") != today:
        fired.clear()
        fired["_d"] = today
    H = [float(c.get("high") if c.get("high") is not None else c["close"]) for c in cs]
    Lo = [float(c.get("low") if c.get("low") is not None else c["close"]) for c in cs]
    for name, L, d in _key_levels_for(st):
        if fired.get(name):
            continue
        up = d == "call"
        beyond = (lambda x: x > L * (1 + KEY_BUFFER_PCT)) if up else (lambda x: x < L * (1 - KEY_BUFFER_PCT))
        failed = (lambda x: x < L * (1 - RETEST_FAIL)) if up else (lambda x: x > L * (1 + RETEST_FAIL))
        # 1) first confirmed break (two straight closes beyond) in the history
        j = next((k for k in range(1, i) if beyond(C[k - 1]) and beyond(C[k])), None)
        if j is None or j >= i - 1:
            continue
        if any(failed(C[k]) for k in range(j, i + 1)):
            fired[name] = "failed"          # break failed — level is dead for today
            continue
        # 2) retest after the break
        touched = any((Lo[k] <= L * (1 + RETEST_TOUCH)) if up else (H[k] >= L * (1 - RETEST_TOUCH))
                      for k in range(j + 1, i))
        if not touched:
            continue
        # 3) push away in the break direction, trend aligned
        if up:
            ok = beyond(C[i]) and C[i] > C[i - 1] and C[i] > VW[i] and e8[i] > e21[i]
        else:
            ok = beyond(C[i]) and C[i] < C[i - 1] and C[i] < VW[i] and e8[i] < e21[i]
        if not ok:
            continue
        fired[name] = "entered"
        desc = (f"{ticker} broke {'above' if up else 'below'} the {name} ${L:.2f}, came back to retest it, "
                f"the level held, and it's pushing {'higher' if up else 'lower'} "
                f"({'above' if up else 'below'} VWAP ${VW[i]:.2f}, trend aligned) — "
                f"{'calls' if up else 'puts'} on the confirmed break.")
        return {"decision": "APPROVE", "ticker": ticker, "direction": d, "tier": "TIER-1",
                "setup": "KEY_LEVEL_RETEST", "key_level": L, "setup_description": desc, "reason": desc,
                "chart_request": {"ticker": ticker, "timeframe": "1m", "indicators": "VWAP,EMA8,EMA21",
                                  "highlight": f"{name} {L:.2f} break & retest"}}
    return None


_REV_LAST_T: dict = {}


def _reversal_decision(ticker: str) -> dict | None:
    """v14.20 REVERSAL EXCEPTION setup. Level = session high (calls) / low (puts)
    snapshotted at the moment of the loss. Only candles AFTER the loss count:
    1) two straight 1-min closes beyond the level = confirmed break (a close
       REVERSAL_FAIL_PCT back through resets it, so a later re-break still counts);
    2) a pullback back into the retest zone (within REVERSAL_RETEST_PCT of the
       level) without failing;
    3) the current bar closes beyond the level, beyond the prior close, on the
       right side of VWAP with 8 EMA vs 21 EMA aligned -> entry."""
    if not _reversal_available(ticker):
        return None
    r = load_state().get("reversal") or {}
    st = _mkt_structure.get(ticker) or {}
    cs = [c for c in (st.get("candles") or []) if c.get("vwap") is not None and c.get("close") is not None]
    if len(cs) < 14:
        return None
    t = str(cs[-1].get("t") or "")
    if _REV_LAST_T.get(ticker) == t:
        return None
    _REV_LAST_T[ticker] = t
    try:
        _bt = datetime.fromisoformat(t.replace("Z", "+00:00")).astimezone(ET)
        if (_bt.hour, _bt.minute) < (9, 45):
            return None
    except Exception:
        return None
    d = r.get("dir")
    try:
        L = float(r.get("level"))
    except Exception:
        return None
    up = d == "call"
    armed_t = str(r.get("armed_t") or "")
    start = next((k for k, c in enumerate(cs) if str(c.get("t") or "") > armed_t), None) if armed_t else 0
    if start is None:
        return None
    C = [float(c["close"]) for c in cs]
    VW = [float(c["vwap"]) for c in cs]
    H = [float(c.get("high") if c.get("high") is not None else c["close"]) for c in cs]
    Lo = [float(c.get("low") if c.get("low") is not None else c["close"]) for c in cs]
    if all(c.get("e8") is not None and c.get("e21") is not None for c in cs[-2:]):
        e8 = [c.get("e8") for c in cs]
        e21 = [c.get("e21") for c in cs]
    else:
        e8, e21 = _ema_list(C, 8), _ema_list(C, 21)
    i = len(C) - 1
    beyond = (lambda x: x > L * (1 + KEY_BUFFER_PCT)) if up else (lambda x: x < L * (1 - KEY_BUFFER_PCT))
    failed = (lambda x: x < L * (1 - REVERSAL_FAIL_PCT)) if up else (lambda x: x > L * (1 + REVERSAL_FAIL_PCT))
    j = None
    for k in range(max(start + 1, 1), i):
        if j is None:
            if beyond(C[k - 1]) and beyond(C[k]) and k - 1 >= start:
                j = k
        elif failed(C[k]):
            j = None
    if j is None or j >= i - 1 or failed(C[i]):
        return None
    zone = (lambda k: Lo[k] <= L * (1 + REVERSAL_RETEST_PCT)) if up else \
           (lambda k: H[k] >= L * (1 - REVERSAL_RETEST_PCT))
    if not any(zone(k) for k in range(j + 1, i)):
        return None
    if up:
        ok = beyond(C[i]) and C[i] > C[i - 1] and C[i] > VW[i] and e8[i] > e21[i]
    else:
        ok = beyond(C[i]) and C[i] < C[i - 1] and C[i] < VW[i] and e8[i] < e21[i]
    if not ok:
        return None
    lost = str(r.get("lost_dir") or "").upper()
    desc = (f"{ticker} reversed on our {lost}S — it broke {'above the high' if up else 'below the low'} "
            f"of the day ${L:.2f}, came back to retest it, the level held, and it's pushing "
            f"{'higher' if up else 'lower'} ({'above' if up else 'below'} VWAP ${VW[i]:.2f}, trend aligned). "
            f"Reversal exception: one shot in the new direction — the day ends when this trade closes.")
    return {"decision": "APPROVE", "ticker": ticker, "direction": d, "tier": "TIER-1",
            "setup": "REVERSAL_RETEST", "key_level": L, "setup_description": desc, "reason": desc,
            "chart_request": {"ticker": ticker, "timeframe": "1m", "indicators": "VWAP,EMA8,EMA21",
                              "highlight": f"Day {'high' if up else 'low'} {L:.2f} reclaim & retest"}}


# ═══════ v14.21 DAY REVERSAL PAPER TEST (Nov 11, Junior) ═══════
# Key-level REVERSALS on the day tickers, PAPER ONLY — no orders, members see
# nothing. Every paper trade is DM'd to Junior exactly like the swing paper
# test. After REV_PAPER_GATE_N closed trades the exit DM carries a go-live
# verdict; going live stays Junior's call.
#   Levels: pre-market high/low, 9:30-9:35 opening-range high/low, prior-day high/low.
#   CALL at support (mirror = PUT at resistance):
#   1) price came DOWN to the level (closed above it earlier in the last 30 min)
#   2) tested it: wick within 0.1% of it or a quick flush through (<= REV_MAX_BELOW closes)
#   3) reclaimed: every close since the last test is back above the level (2+ closes)
#   4) confirmation within REV_FRESH_BARS of the test: close above VWAP, 8 EMA > 21 EMA,
#      close above the prior bar, and reaction volume >= REV_VOL_MULT x average
#   Once per level per ticker per day. Real contract (live day selector), sim
#   fill at the ask, exits at the bid, managed with the live day rules.
REV_PAPER_ON = os.environ.get("REV_PAPER", "1") == "1"
REV_PAPER_GATE_N = int(os.environ.get("REV_PAPER_GATE_N", "10"))
REV_PAPER_GATE_WR = float(os.environ.get("REV_PAPER_GATE_WR", "0.50"))
REV_PAPER_MAX_DAY = int(os.environ.get("REV_PAPER_MAX_DAY", "4"))
REV_LOOKBACK = int(os.environ.get("REV_LOOKBACK", "30"))
REV_TOUCH_PCT = float(os.environ.get("REV_TOUCH_PCT", "0.001"))
REV_MAX_BELOW = int(os.environ.get("REV_MAX_BELOW", "8"))
REV_FRESH_BARS = int(os.environ.get("REV_FRESH_BARS", "12"))
REV_VOL_MULT = float(os.environ.get("REV_VOL_MULT", "1.2"))
_REVBOOK_TAG = "REVBOOK:"
_REVP_LAST_T: dict = {}
_PDHL_CACHE: dict = {}


def _prior_day_hl(ticker: str) -> tuple:
    today = datetime.now(ET).date().isoformat()
    hit = _PDHL_CACHE.get(ticker)
    if hit and hit[0] == today:
        return hit[1], hit[2]
    hi = lo = None
    try:
        for b in reversed(_daily_bars(ticker, 5) or []):
            d = datetime.fromisoformat(str(b.get("t")).replace("Z", "+00:00")).astimezone(ET).date().isoformat()
            if d < today:
                hi, lo = float(b["h"]), float(b["l"])
                break
    except Exception as e:
        log.warning(f"prior-day levels {ticker}: {e}")
    if hi:
        _PDHL_CACHE[ticker] = (today, hi, lo)
    return hi, lo


def _revp_book() -> dict:
    b = load_state().get("rev_paper") or {}
    b.setdefault("open", [])
    b.setdefault("closed", [])
    b.setdefault("fired", {})
    b.setdefault("stats", {"n": 0, "w": 0, "l": 0, "sum_pct": 0.0, "skips": 0})
    return b


def _revp_save(b: dict):
    with _state_lock:
        st = load_state()
        st["rev_paper"] = b
        _commit(st)


def _revp_dm(msg: str, b: dict | None = None):
    import base64, zlib
    body = msg[:1350]
    if b is not None:
        slim = {"open": b.get("open", []), "closed": (b.get("closed") or [])[-6:],
                "stats": b.get("stats")}
        foot = "\n-# " + _REVBOOK_TAG + base64.b64encode(
            zlib.compress(json.dumps(slim, separators=(",", ":"), default=str).encode(), 9)).decode()
        if len(body) + len(foot) < 1900:
            body += foot
    send_emergency_dm(body, prefix="🧪 **DAY REVERSAL PAPER TEST** (no real orders)")


def _revp_resync_from_dm():
    """Boot: rebuild the reversal paper book from the newest REVBOOK footer (Render wipes /tmp)."""
    import base64, zlib
    if load_state().get("rev_paper") or not JUNIOR_USER_IDS:
        return
    try:
        hdr = {"Authorization": f"Bot {DISCORD_BOT_TOKEN}", "Content-Type": "application/json"}
        dm = requests.post(f"{DISCORD_API}/users/@me/channels", headers=hdr,
                           json={"recipient_id": JUNIOR_USER_IDS[0]}, timeout=10)
        if dm.status_code not in (200, 201):
            return
        r = requests.get(f"{DISCORD_API}/channels/{dm.json()['id']}/messages",
                         headers=hdr, params={"limit": 100}, timeout=10)
        if r.status_code != 200:
            return
        for m in r.json():                       # newest first
            c = m.get("content") or ""
            if _REVBOOK_TAG in c:
                enc = c.split(_REVBOOK_TAG, 1)[1].strip().split()[0]
                b = json.loads(zlib.decompress(base64.b64decode(enc)).decode())
                b.setdefault("open", []); b.setdefault("closed", []); b.setdefault("fired", {})
                b.setdefault("stats", {"n": 0, "w": 0, "l": 0, "sum_pct": 0.0, "skips": 0})
                _revp_save(b)
                log.info(f"REV PAPER book restored from DM: {len(b['open'])} open, {b['stats'].get('n')} closed")
                return
    except Exception as e:
        log.warning(f"rev paper resync failed: {e}")


def _revp_levels(ticker: str, st: dict) -> list:
    """(name, level, direction): supports -> calls, resistances -> puts."""
    out = []
    if st.get("pm_low"):
        out.append(("pre-market low", float(st["pm_low"]), "call"))
    if st.get("pm_high"):
        out.append(("pre-market high", float(st["pm_high"]), "put"))
    if st.get("or_locked"):
        if st.get("or_low"):
            out.append(("opening-range low", float(st["or_low"]), "call"))
        if st.get("or_high"):
            out.append(("opening-range high", float(st["or_high"]), "put"))
    pdh, pdl = _prior_day_hl(ticker)
    if pdl:
        out.append(("yesterday's low", pdl, "call"))
    if pdh:
        out.append(("yesterday's high", pdh, "put"))
    return out


def _revp_detect(ticker: str, st: dict, fired: set) -> dict | None:
    cs = []
    for c in (st.get("candles") or []):
        if c.get("close") is None or c.get("vwap") is None:
            continue
        try:
            _ct = datetime.fromisoformat(str(c.get("t")).replace("Z", "+00:00")).astimezone(ET)
        except Exception:
            continue
        if _ct.hour * 60 + _ct.minute >= 570:          # regular session only
            cs.append(c)
    if len(cs) < 8:
        return None
    try:
        _lt = datetime.fromisoformat(str(cs[-1].get("t")).replace("Z", "+00:00")).astimezone(ET)
        if _lt.hour * 60 + _lt.minute < 580:            # 9:40 earliest
            return None
    except Exception:
        return None
    C = [float(c["close"]) for c in cs]
    H = [float(c.get("high") if c.get("high") is not None else c["close"]) for c in cs]
    Lo = [float(c.get("low") if c.get("low") is not None else c["close"]) for c in cs]
    VW = [float(c["vwap"]) for c in cs]
    V = [float(c.get("volume") or 0) for c in cs]
    if all(c.get("e8") is not None and c.get("e21") is not None for c in cs[-2:]):
        e8 = [c.get("e8") for c in cs]
        e21 = [c.get("e21") for c in cs]
    else:
        e8, e21 = _ema_list(C, 8), _ema_list(C, 21)
    i = len(C) - 1
    lo_k = max(0, i - REV_LOOKBACK)
    for name, L, d in _revp_levels(ticker, st):
        if name in fired:
            continue
        up = d == "call"
        buf = KEY_BUFFER_PCT
        if up:
            tested = lambda k: Lo[k] <= L * (1 + REV_TOUCH_PCT)
            back = lambda x: x > L * (1 + buf)
            beyond = lambda x: x < L * (1 - buf)
        else:
            tested = lambda k: H[k] >= L * (1 - REV_TOUCH_PCT)
            back = lambda x: x < L * (1 - buf)
            beyond = lambda x: x > L * (1 + buf)
        ks = next((k for k in range(i - 2, lo_k - 1, -1) if tested(k)), None)   # last test bar
        if ks is None or i - ks > REV_FRESH_BARS:
            continue
        if not all(back(C[k]) for k in range(ks + 1, i + 1)) or i - ks < 2:
            continue                                        # not reclaimed (2+ closes back)
        k0 = next((k for k in range(lo_k, ks + 1) if tested(k)), ks)              # first test bar
        if not any(back(C[k]) for k in range(lo_k, k0)):
            continue                                        # didn't come TO the level from the right side
        n_beyond = sum(1 for k in range(k0, ks + 1) if beyond(C[k]))
        if n_beyond > REV_MAX_BELOW:
            continue                                        # that was a real breakdown, not a flush
        if up:
            conf = C[i] > VW[i] and e8[i] > e21[i] and C[i] > C[i - 1]
        else:
            conf = C[i] < VW[i] and e8[i] < e21[i] and C[i] < C[i - 1]
        if not conf:
            continue
        base = [v for v in V[max(0, k0 - 20):k0] if v > 0]
        react = max(V[ks:i + 1]) if V[ks:i + 1] else 0
        vr = (react / (sum(base) / len(base))) if (base and len(base) >= 5) else None
        if vr is not None and vr < REV_VOL_MULT:
            continue
        ext = min(Lo[k0:ks + 1]) if up else max(H[k0:ks + 1])
        kind = "failed breakdown" if (up and n_beyond) else "failed breakout" if n_beyond else \
               ("bounce" if up else "rejection")
        return {"name": name, "level": round(L, 2), "dir": d, "kind": kind, "extreme": round(ext, 2),
                "closes_through": n_beyond, "vol_ratio": round(vr, 2) if vr else None,
                "px": C[i], "vwap": VW[i]}
    return None


def _revp_scan(ticker: str):
    """Called on every new 1-min candle in the day window (same loop as the live scanner)."""
    if not REV_PAPER_ON:
        return
    st = _mkt_structure.get(ticker) or {}
    t = str(((st.get("candles") or [{}])[-1]).get("t") or "")
    if not t or _REVP_LAST_T.get(ticker) == t:
        return
    _REVP_LAST_T[ticker] = t
    b = _revp_book()
    today = datetime.now(ET).date().isoformat()
    if (b.get("fired") or {}).get("_d") != today:
        b["fired"] = {"_d": today}
    if any(o["ticker"] == ticker for o in b["open"]):
        return
    if sum(1 for k, v in b["fired"].items() if k != "_d" for _ in v) >= REV_PAPER_MAX_DAY:
        return
    sig = _revp_detect(ticker, st, set(b["fired"].get(ticker) or []))
    if not sig:
        return
    b["fired"].setdefault(ticker, []).append(sig["name"])
    up = sig["dir"] == "call"
    why = (f"{ticker} came {'down' if up else 'up'} to the {sig['name']} ${sig['level']:.2f}, "
           f"{'flushed through it (' + str(sig['closes_through']) + ' close(s)) and' if sig['closes_through'] else 'tagged it and'} "
           f"got rejected (extreme ${sig['extreme']:.2f}), reclaimed the level, and is now "
           f"{'above' if up else 'below'} VWAP ${sig['vwap']:.2f} with the 8/21 EMA turned "
           f"{'up' if up else 'down'}"
           + (f", reaction volume {sig['vol_ratio']:.1f}x normal" if sig.get("vol_ratio") else "") + ".")
    g1, g2 = globals().get("_last_selection_tier"), globals().get("_last_itm_reason")
    try:
        occ, strike, _ask = select_contract(ticker, sig["dir"])
        why_none = globals().get("_last_itm_reason") or "no contract fit the day selection rules"
    finally:
        globals()["_last_selection_tier"], globals()["_last_itm_reason"] = g1, g2
    q = _live_option_quote(occ) if occ else None
    ask = float((q or {}).get("ask") or 0)
    bid = float((q or {}).get("bid") or 0)
    if not occ or ask <= 0:
        b["stats"]["skips"] = int(b["stats"].get("skips") or 0) + 1
        _revp_save(b)
        _revp_dm(f"⏭️ **{ticker} {sig['dir'].upper()} — {sig['kind']} at the {sig['name']} — no paper entry.**\n"
                 f"{why}\nContract: {why_none}.", b)
        return
    bud = (_sizing_cash() or 0) * DAY_ITM_BUDGET_PCT
    lq = int(bud // (ask * 100)) if ask > 0 else 0
    if lq == 0 and 0 < ask * 100 <= bud:
        lq = 1
    lq = min(lq, MAX_CONTRACTS)
    pos = {"ticker": ticker, "direction": sig["dir"], "occ": occ, "entry": round(ask, 2),
           "opened": datetime.now(ET).strftime("%Y-%m-%d %H:%M"), "level": sig["level"],
           "level_name": sig["name"], "kind": sig["kind"], "spot_in": sig["px"],
           "live_qty": lq, "peak": 0.0, "trough": 0.0, "floor": None, "trimmed": False,
           "trim_pct": None, "last_bid": None, "why": why}
    b["open"].append(pos)
    _revp_save(b)
    stt = b["stats"]
    _revp_dm(
        f"🟢 **PAPER ENTRY — {ticker} {sig['dir'].upper()}** (key-level reversal: {sig['kind']} at the {sig['name']})\n"
        f"Why: {why}\n"
        f"Contract: **{_fmt_occ(occ)}** — sim fill ${ask:.2f} at the ask (bid ${bid:.2f})"
        + (f" | live sizing would buy {lq} = ${ask * 100 * lq:.0f}\n" if lq else " | too pricey for live sizing today (tracked anyway)\n")
        + f"Plan (live day rules): -{_stop_pct():.0%} stop, "
        + (f"half off at +{DAY_TRIM_AT:.0%}, " if lq >= 2 else "")
        + f"trail +10%→+5%, +15%→+10% …, out by 3:45.\n"
        f"Paper record so far: {stt['w']}W / {stt['l']}L ({stt['n']}/{REV_PAPER_GATE_N} trades toward the go-live check)", b)


def _revp_verdict(stt: dict) -> str:
    n = int(stt.get("n") or 0)
    if n < REV_PAPER_GATE_N:
        return f"{n}/{REV_PAPER_GATE_N} trades toward the go-live check."
    wr = stt["w"] / n
    avg = stt["sum_pct"] / n
    ok = wr >= REV_PAPER_GATE_WR and avg > 0
    return (f"📊 **{n}-trade check: {stt['w']}W / {stt['l']}L ({wr:.0%} win), avg {avg:+.1%} per trade — "
            + ("PASSES the bar (wins outweigh losses). Ready to go live when you say so.**" if ok else
               f"NOT ready (needs {REV_PAPER_GATE_WR:.0%}+ win rate and positive average). Keep testing.**"))


def _revp_close(b: dict, p: dict, bid: float, reason: str) -> dict:
    fill = float(p["entry"])
    pnl = (bid - fill) / fill
    res = (0.5 * float(p["trim_pct"]) + 0.5 * pnl) if (p.get("trimmed") and p.get("trim_pct") is not None) else pnl
    rec = {"ticker": p["ticker"], "dir": p["direction"], "kind": p.get("kind"), "level_name": p.get("level_name"),
           "occ": p["occ"], "entry": fill, "exit": round(bid, 2), "pct": round(res, 4),
           "peak": round(float(p.get("peak") or 0), 4), "trough": round(float(p.get("trough") or 0), 4),
           "reason": reason, "opened": p.get("opened"), "closed": datetime.now(ET).strftime("%Y-%m-%d %H:%M"),
           "live_qty": p.get("live_qty")}
    b["closed"] = ((b.get("closed") or []) + [rec])[-40:]
    stt = b["stats"]
    stt["n"] = int(stt.get("n") or 0) + 1
    stt["w" if res > 0 else "l"] = int(stt.get("w" if res > 0 else "l") or 0) + 1
    stt["sum_pct"] = round(float(stt.get("sum_pct") or 0) + res, 4)
    return rec


def revp_monitor():
    """Manage open reversal paper trades with the live day rules (throttled 30s)."""
    b = _revp_book()
    if not b["open"]:
        return
    st0 = load_state()
    if time_module.time() - float(st0.get("revp_mon_ts") or 0) < 30:
        return
    with _state_lock:
        st1 = load_state(); st1["revp_mon_ts"] = time_module.time(); _commit(st1)
    now = datetime.now(ET)
    flat_time = (now.hour, now.minute) >= _flatten_time(now.date())
    quotes = _option_quotes_bulk([p["occ"] for p in b["open"]])
    keep, closes = [], []
    for p in b["open"]:
        q = quotes.get(p["occ"].replace(" ", "")) or {}
        bid = float(q.get("bid") or 0)
        if bid <= 0:
            if flat_time and p.get("last_bid"):
                closes.append(_revp_close(b, p, float(p["last_bid"]), "end-of-day flatten (last bid)"))
            else:
                keep.append(p)
            continue
        fill = float(p["entry"])
        pnl = (bid - fill) / fill
        p["last_bid"] = bid
        p["peak"] = max(float(p.get("peak") or 0), pnl)
        p["trough"] = min(float(p.get("trough") or 0), pnl)
        if int(p.get("live_qty") or 0) >= 2 and not p.get("trimmed") and pnl >= DAY_TRIM_AT:
            p["trimmed"] = True
            p["trim_pct"] = round(pnl, 4)
        want = None
        for thr, lock in DAY_LADDER:
            if p["peak"] >= thr:
                want = lock
        if want is not None and (p.get("floor") is None or want > float(p["floor"])):
            p["floor"] = want
        floor = p.get("floor")
        reason = None
        if pnl <= -_stop_pct():
            reason = f"stop -{_stop_pct():.0%}"
        elif floor is not None and pnl <= float(floor):
            reason = f"trail floor {float(floor):+.0%} hit"
        elif pnl >= DAY_TARGET_PCT:
            reason = f"runner cap +{DAY_TARGET_PCT:.0%}"
        elif flat_time:
            reason = "end-of-day flatten"
        if reason:
            closes.append(_revp_close(b, p, bid, reason))
        else:
            keep.append(p)
    b["open"] = keep
    _revp_save(b)
    for rec in closes:
        stt = b["stats"]
        _revp_dm(f"{'✅' if rec['pct'] > 0 else '❌'} **PAPER EXIT — {rec['ticker']} {rec['dir'].upper()}** "
                 f"({rec['kind']} at the {rec['level_name']}) — {rec['reason']}\n"
                 f"${rec['entry']:.2f} → ${rec['exit']:.2f} | result **{rec['pct']:+.1%}** "
                 f"(peak {rec['peak']:+.0%}, worst {rec['trough']:+.0%}) | in {rec['opened'][11:]} → out {rec['closed'][11:]}\n"
                 f"Paper record: {stt['w']}W / {stt['l']}L | avg {stt['sum_pct'] / max(stt['n'], 1):+.1%} per trade\n"
                 + _revp_verdict(stt), b)


def _revp_summary() -> dict:
    b = _revp_book()
    stt = b["stats"]
    n = int(stt.get("n") or 0)
    return {"on": REV_PAPER_ON, "n": n, "w": stt.get("w", 0), "l": stt.get("l", 0),
            "sum_pct": stt.get("sum_pct", 0.0), "open": len(b["open"]), "skips": stt.get("skips", 0),
            "ready": bool(n >= REV_PAPER_GATE_N and stt["w"] / n >= REV_PAPER_GATE_WR
                          and float(stt.get("sum_pct") or 0) > 0) if n else False}


# ── SHADOW SCORECARD: setups tracked live with NO orders ─────────────────────
SHADOW_ON = os.environ.get("SHADOW_SCORECARD", "1") == "1"
# underlying move ~ +20% / -30% on a near-the-money weekly
_SHADOW_TS = {"TSLA": (0.0085, 0.0125), "NVDA": (0.006, 0.009), "SPY": (0.0023, 0.0035)}
_SHADOW_DAY: dict = {}


def _shadow_track(ticker: str, levels: dict | None = None):
    """Detect alternative setups on each new candle, open a paper position for
    the first trigger of each setup per ticker per day, and resolve it with the
    live exit logic (target / stop / break-even after half the target)."""
    if not SHADOW_ON:
        return
    try:
        st = _mkt_structure.get(ticker) or {}
        cs = [c for c in (st.get("candles") or []) if c.get("close") is not None]
        if len(cs) < 3:
            return
        today = datetime.now(ET).date().isoformat()
        d = _SHADOW_DAY.get(ticker)
        if not d or d.get("date") != today:
            d = _SHADOW_DAY[ticker] = {"date": today, "last_t": "", "fired": set(), "open": []}
        t = str(cs[-1].get("t") or "")
        if t == d["last_t"]:
            return
        d["last_t"] = t
        px = float(cs[-1]["close"]); prev = float(cs[-2]["close"])
        bt = datetime.fromisoformat(t.replace("Z", "+00:00")).astimezone(ET)
        mins = bt.hour * 60 + bt.minute
        tg, sl = _SHADOW_TS.get(ticker, (0.006, 0.009))
        # resolve open paper trades
        still = []
        for o in d["open"]:
            mv = (px - o["px"]) / o["px"] * (1 if o["dir"] == "call" else -1)
            o["peak"] = max(o["peak"], mv)
            o["trough"] = min(float(o.get("trough") or 0), mv)
            o["mv"] = mv
            o["exit_px"] = px
            floor = 0.0 if o["peak"] >= tg / 2 else -sl
            if mv >= tg:
                _shadow_record(o, "W")
            elif mv <= floor:
                _shadow_record(o, "S" if floor == 0.0 else "L")
            else:
                still.append(o)
        d["open"] = still
        if mins < 575:
            return
        vw = st.get("vwap")
        trig = []
        levels = levels or {}
        lv = {"PMH": levels.get("pmh"), "PML": levels.get("pml"),
              "PRE-MKT HIGH": st.get("pm_high"), "PRE-MKT LOW": st.get("pm_low")}
        closes = [float(c["close"]) for c in cs]
        # key-level failed break -> reversal
        for name, L in lv.items():
            if not L:
                continue
            if max(closes[-4:-1]) > L * 1.0005 and px < L <= prev * 1.0005:
                trig.append(("KEY-LEVEL REVERSAL", "put"))
            if min(closes[-4:-1]) < L * 0.9995 and px > L >= prev * 0.9995:
                trig.append(("KEY-LEVEL REVERSAL", "call"))
        # 5-min opening range break
        oh, ol = st.get("or_high"), st.get("or_low")
        if oh and ol and mins <= 600:
            if prev <= oh < px:
                trig.append(("ORB-5", "call"))
            if prev >= ol > px:
                trig.append(("ORB-5", "put"))
        # 15-min opening range break
        if mins >= 585:
            if "or15" not in d:
                rng = [float(c["close"]) for c in cs
                       if (datetime.fromisoformat(str(c.get("t")).replace("Z", "+00:00")).astimezone(ET).hour * 60
                           + datetime.fromisoformat(str(c.get("t")).replace("Z", "+00:00")).astimezone(ET).minute) < 585]
                d["or15"] = (max(rng), min(rng)) if len(rng) >= 10 else None
            if d.get("or15"):
                h15, l15 = d["or15"]
                if prev <= h15 < px and (not vw or px > vw):
                    trig.append(("ORB-15", "call"))
                if prev >= l15 > px and (not vw or px < vw):
                    trig.append(("ORB-15", "put"))
        # stretched from VWAP -> first reversal candle
        if vw and len(closes) >= 6:
            x = {"TSLA": 0.008, "NVDA": 0.006, "SPY": 0.0025}.get(ticker, 0.006)
            dv = (prev - vw) / vw
            if dv > x and px < prev and prev >= max(closes[-6:-2]):
                trig.append(("VWAP-EXTENSION FADE", "put"))
            if dv < -x and px > prev and prev <= min(closes[-6:-2]):
                trig.append(("VWAP-EXTENSION FADE", "call"))
        # break & retest: level breaks, price comes back to it (within 0.1%) without
        # closing >0.2% through, then the next push closes away in the break direction
        br = d.setdefault("breaks", {})
        _lv_all = {"PMH": levels.get("pmh"), "PML": levels.get("pml"),
                   "PRE-MKT HIGH": st.get("pm_high"), "PRE-MKT LOW": st.get("pm_low"),
                   "OR HIGH": oh if st.get("or_locked") else None,
                   "OR LOW": ol if st.get("or_locked") else None}
        for _nm, _L in _lv_all.items():
            if not _L:
                continue
            _b = br.get(_nm)
            if not _b:
                if prev <= _L < px:
                    br[_nm] = {"dir": "call", "n": 0, "touched": False}
                elif prev >= _L > px:
                    br[_nm] = {"dir": "put", "n": 0, "touched": False}
                continue
            if _b.get("done"):
                continue
            _b["n"] += 1
            if _b["n"] > 20:
                _b["done"] = True
                continue
            if _b["dir"] == "call":
                if px < _L * 0.998:
                    _b["done"] = True
                elif px <= _L * 1.001:
                    _b["touched"] = True
                elif _b["touched"] and px > prev:
                    trig.append(("BREAK & RETEST", "call")); _b["done"] = True
            else:
                if px > _L * 1.002:
                    _b["done"] = True
                elif px >= _L * 0.999:
                    _b["touched"] = True
                elif _b["touched"] and px < prev:
                    trig.append(("BREAK & RETEST", "put")); _b["done"] = True
        for name, direction in trig:
            if name in d["fired"]:
                continue
            d["fired"].add(name)
            _sctx = {"hhmm": bt.strftime("%H:%M")}
            try:
                if vw:
                    _sctx["vwap_dist"] = round((px - float(vw)) / float(vw), 4)
                _vv = [float(c.get("volume") or 0) for c in cs[-21:-1]]
                if _vv and sum(_vv) > 0:
                    _sctx["vol_ratio"] = round(float(cs[-1].get("volume") or 0) / (sum(_vv) / len(_vv)), 2)
                _sp = _mkt_structure.get("SPY") or {}
                _scs = [c for c in (_sp.get("candles") or []) if c.get("close") is not None]
                if _scs and _sp.get("vwap"):
                    _up = float(_scs[-1]["close"]) > float(_sp["vwap"])
                    _sctx["with_spy"] = _up if direction == "call" else (not _up)
            except Exception:
                pass
            d["open"].append({"setup": name, "tk": ticker, "dir": direction, "px": px,
                              "t": bt.strftime("%H:%M"), "date": today, "peak": 0.0,
                              "trough": 0.0, "ctx": _sctx})
            log.info(f"SHADOW: {name} {ticker} {direction} @ {px:.2f} {bt.strftime('%H:%M')}")
    except Exception as e:
        log.warning(f"shadow track {ticker} failed: {e}")


def _shadow_record(o: dict, result: str):
    with _state_lock:
        s = load_state()
        lg = s.get("shadow_log") or []
        lg.append({"setup": o["setup"], "tk": o["tk"], "dir": o["dir"], "date": o["date"],
                   "t": o["t"], "r": result})
        s["shadow_log"] = lg[-300:]
        _commit(s)
    if not JOURNAL_DAY:
        return
    # v14.15 journal: shadow results are scored in OPTION terms using the same
    # approximation the scorecard uses (target ~ +20%, stop ~ -30% of premium)
    try:
        tg, sl = _SHADOW_TS.get(o["tk"], (0.006, 0.009))
        _scale = 0.20 / tg
        _mv = float(o.get("mv") or 0)
        _pct_opt = 0.0 if result == "S" else (0.20 if result == "W" and _mv >= tg else
                                              max(-0.30, min(0.20, _mv * _scale)))
        if result == "W" and _pct_opt <= 0:
            _pct_opt = 0.01
        if result == "L" and _pct_opt >= 0:
            _pct_opt = -0.01
        try:
            _hh, _mm = (int(x) for x in str(o.get("t") or "0:0").split(":"))
            _mins = round(datetime.now(ET).hour * 60 + datetime.now(ET).minute - (_hh * 60 + _mm), 1)
        except Exception:
            _mins = None
        journal_add({"kind": "shadow", "ticker": o["tk"], "dir": o["dir"], "setup": o["setup"],
                     "entry": o.get("px"), "exit": o.get("exit_px"), "pct": round(_pct_opt, 4),
                     "peak": round(float(o.get("peak") or 0) * _scale, 4),
                     "trough": round(float(o.get("trough") or 0) * _scale, 4),
                     "stock_fav": round(_mv, 4), "mins": _mins, "opened": o.get("date"),
                     "exit_reason": o.get("closed_by") or {"W": "target", "L": "stop",
                                                           "S": "scratch at break-even"}.get(result, ""),
                     "result": result, "ctx": o.get("ctx") or {}}, flush=False)
    except Exception as _sje:
        log.warning(f"journal (shadow) failed: {_sje}")


def _shadow_close_window():
    """Window end: unresolved paper trades are scored by where price sits now."""
    for tk, d in list(_SHADOW_DAY.items()):
        st = _mkt_structure.get(tk) or {}
        cs = st.get("candles") or []
        if not cs or not d.get("open"):
            continue
        px = float(cs[-1]["close"])
        for o in d["open"]:
            mv = (px - o["px"]) / o["px"] * (1 if o["dir"] == "call" else -1)
            o["mv"] = mv
            o["exit_px"] = px
            o["closed_by"] = "window end"
            _shadow_record(o, "W" if mv > 0 else "L")
        d["open"] = []


def _shadow_summary() -> dict:
    lg = load_state().get("shadow_log") or []
    out = {}
    for r in lg:
        a = out.setdefault(r["setup"], {"W": 0, "L": 0, "S": 0})
        a[r["r"]] = a.get(r["r"], 0) + 1
    for k, a in out.items():
        n = a["W"] + a["L"] + a["S"]
        a["n"] = n
        a["win_rate"] = round(a["W"] / n, 3) if n else None
    return out


def _gate_entry_quality(ticker: str, direction: str, now_et=None, skip_chop: bool = False) -> tuple:
    """v14.12 HARD GATES enforced in code AFTER the model approves (the prompt is
    advice; these are law). Returns (ok, reason)."""
    if not QUALITY_GATES:
        return True, ""
    now_et = now_et or datetime.now(ET)
    try:
        _h, _m = (int(x) for x in ENTRY_START_ET.split(":"))
        if (now_et.hour, now_et.minute) < (_h, _m):
            return False, f"opening-noise gate — no entries before {ENTRY_START_ET} ET"
    except Exception:
        pass
    st = _mkt_structure.get(ticker) or {}
    cs = st.get("candles") or []
    if not cs:
        return True, ""
    try:
        last = float(cs[-1].get("close"))
    except Exception:
        return True, ""
    vwap = st.get("vwap")
    if vwap:
        if direction == "call" and last <= vwap:
            return False, f"VWAP gate — calls need price above VWAP ({last:.2f} vs VWAP {vwap:.2f})"
        if direction == "put" and last >= vwap:
            return False, f"VWAP gate — puts need price below VWAP ({last:.2f} vs VWAP {vwap:.2f})"
    ind = _indicators(cs)
    e8, e21 = ind.get("ema8"), ind.get("ema21")
    if e8 is not None and e21 is not None:
        if direction == "call" and e8 <= e21:
            return False, f"trend gate — calls need 8 EMA above 21 EMA ({e8} vs {e21})"
        if direction == "put" and e8 >= e21:
            return False, f"trend gate — puts need 8 EMA below 21 EMA ({e8} vs {e21})"
    q = _chop_metrics(cs)
    if q.get("chop") and not (DROUGHT_LOOSEN and _drought_mode()) and not skip_chop:
        return False, (f"chop gate — price flipped across VWAP {q.get('vwap_flips')}x (last 20 min) / "
                       f"8-21 EMA crossed {q.get('ema_crosses')}x (last 15 min); no clean trend")
    return True, ""


def _gate_key_levels(ticker: str, direction: str) -> tuple:
    """v14.14: no entries while price chops INSIDE the pre-market range.
    Falls back to the opening range if pre-market levels are missing."""
    if not KEY_LEVEL_GATE:
        return True, ""
    st = _mkt_structure.get(ticker) or {}
    hi, lo, lbl = st.get("pm_high"), st.get("pm_low"), "pre-market"
    if not hi or not lo:
        if st.get("or_locked"):
            hi, lo, lbl = st.get("or_high"), st.get("or_low"), "opening-range"
    if not hi or not lo:
        log.warning(f"KEY-LEVEL gate: no levels for {ticker} — gate open")
        return True, ""
    cs_all = st.get("candles") or []
    closes = [float(c["close"]) for c in cs_all if c.get("close") is not None]
    n = max(1, KEY_HOLD_BARS)
    if len(closes) < n:
        return False, "not enough candles to confirm a key-level break"
    tail = closes[-n:]
    hi, lo = float(hi), float(lo)
    if direction == "call" and all(c > hi * (1 + KEY_BUFFER_PCT) for c in tail):
        return True, ""                      # confirmed break above the range
    if direction == "put" and all(c < lo * (1 - KEY_BUFFER_PCT) for c in tail):
        return True, ""                      # confirmed break below the range
    # Inside (or not yet through) the range: trade it ONLY if the tape is clean.
    q = _chop_metrics(cs_all)
    rng15 = closes[-15:]
    tight = (len(rng15) >= 10 and (max(rng15) - min(rng15)) / closes[-1] < SIDEWAYS_MAX_RANGE)
    if q.get("chop") or tight:
        why = (f"VWAP crossed {q.get('vwap_flips')}x in 20 min / EMAs crossed {q.get('ema_crosses')}x in 15 min"
               if q.get("chop") else
               f"last 15 min stuck in a {(max(rng15) - min(rng15)) / closes[-1]:.2%} range")
        edge = (f"above the {lbl} high ${hi:.2f}" if direction == "call" else f"below the {lbl} low ${lo:.2f}")
        return False, (f"CHOP inside the {lbl} range ${lo:.2f}-${hi:.2f} ({why}) — sitting in cash "
                       f"until price closes {n} bars {edge}")
    return True, ""                          # clean trend/reversal inside the range: allowed


def _indicators(candles: list) -> dict:
    """8/21 EMA, RSI(14), 10-candle volume avg, EMA-spread widening from 1-min candles."""
    out = {"ema8": None, "ema21": None, "rsi14": None, "spread_widening": None}
    try:
        closes = [c.get("close") for c in candles if c.get("close") is not None]
        vols = [c.get("volume") or 0 for c in candles]
        n = len(closes)
        def _ema_of(series, period):
            if len(series) < period:
                return None
            k = 2.0 / (period + 1)
            e = sum(series[:period]) / float(period)
            for x in series[period:]:
                e = x * k + e * (1 - k)
            return e
        e8 = _ema_of(closes, 8)
        e21 = _ema_of(closes, 21)
        out["ema8"] = round(e8, 2) if e8 is not None else None
        out["ema21"] = round(e21, 2) if e21 is not None else None
        if n >= 15:
            gains = 0.0
            losses = 0.0
            for i in range(n - 14, n):
                d = closes[i] - closes[i - 1]
                if d >= 0:
                    gains += d
                else:
                    losses -= d
            avg_l = losses / 14.0
            avg_g = gains / 14.0
            out["rsi14"] = 100.0 if avg_l == 0 else round(100.0 - 100.0 / (1.0 + avg_g / avg_l), 1)
        if len(vols) >= 10:
            out["vol_avg10"] = int(sum(vols[-10:]) / 10.0)
            out["last_vol"] = vols[-1]
        if e8 is not None and e21 is not None:
            out["spread"] = round(abs(e8 - e21), 3)
            p8 = _ema_of(closes[:-3], 8)
            p21 = _ema_of(closes[:-3], 21)
            if p8 is not None and p21 is not None:
                out["spread_widening"] = abs(e8 - e21) > abs(p8 - p21)
    except Exception as e:
        log.warning("indicators failed: " + str(e))
    return out

def _structure_context(ticker: str, pmh, pml) -> str:
    st = _mkt_structure.get(ticker)
    if not st:
        return ""
    L = ["SESSION STRUCTURE (authoritative in-window memory - a recorded cross DID occur in-window even if price has since moved; judge Condition A/B break-and-hold from these events, do NOT require witnessing the cross on the current candle):"]
    L.append("  Day open: " + str(st.get("day_open")) + " | Session high: " + str(st.get("day_high")) + " | Session low: " + str(st.get("day_low")))
    cr = st.get("crosses", {})
    cc = st.get("cross_counts", {})
    def _line(name, level, dn, up, dn_lbl, up_lbl):
        if not level:
            return
        ev = []
        if dn in cr:
            ev.append(dn_lbl + " at " + cr[dn] + " ET")
        if up in cr:
            ev.append(up_lbl + " at " + cr[up] + " ET")
        _n = int(cc.get(dn.rsplit("_", 2)[0], 0))
        cnt = (" [crossed " + str(_n) + "x in-window" + (" — CHOP ZONE, no entries off this anchor" if _n >= 3 else "") + "]") if _n else ""
        L.append("  " + name + " " + str(level) + ": " + ("; ".join(ev) if ev else "not crossed in-window yet") + cnt)
    _line("PML", pml, "pml_break_down", "pml_reclaim_up", "BROKEN DOWN", "RECLAIMED UP")
    _line("PMH", pmh, "pmh_reject_down", "pmh_break_up", "rejected back down", "BROKEN UP")
    _line("PRE-MARKET LOW", st.get("pm_low"), "pmlow_break_down", "pmlow_reclaim_up", "BROKEN DOWN", "RECLAIMED UP")
    _line("PRE-MARKET HIGH", st.get("pm_high"), "pmhigh_reject_down", "pmhigh_break_up", "rejected back down", "BROKEN UP")
    if st.get("or_locked"):
        _line("OPENING-RANGE LOW", st.get("or_low"), "orl_break_down", "orl_reclaim_up", "BROKEN DOWN", "RECLAIMED UP")
        _line("OPENING-RANGE HIGH", st.get("or_high"), "orh_reject_down", "orh_break_up", "rejected back down", "BROKEN UP")
    elif st.get("or_high") is not None:
        L.append("  Opening range: forming (locks 9:35) currently " + str(st.get("or_low")) + "-" + str(st.get("or_high")))
    cs = st.get("candles", [])
    if st.get("vwap") and cs:
        try:
            _lc = float(cs[-1].get("close"))
            _q = _chop_metrics(cs)
            L.append("  VWAP (session): " + str(st.get("vwap")) + " — price is "
                     + ("ABOVE (calls side)" if _lc > st["vwap"] else "BELOW (puts side)")
                     + " | VWAP flips last 20 bars: " + str(_q.get("vwap_flips"))
                     + " | 8/21 EMA crosses last 15 bars: " + str(_q.get("ema_crosses"))
                     + ((" — CHOP" + ("" if (DROUGHT_LOOSEN and _drought_mode()) else ", NO_TRADE")) if _q.get("chop") else ""))
        except Exception:
            pass
    try:
        ind = _indicators(cs)
        if ind.get("ema8") is not None:
            _sw = ind.get("spread_widening")
            _swtxt = " WIDENING" if _sw else (" narrowing/flat" if _sw is not None else "")
            L.append("  INDICATORS (1-min): 8EMA " + str(ind.get("ema8")) + " | 21EMA " + str(ind.get("ema21")) + " | RSI14 " + str(ind.get("rsi14")) + " | last vol " + str(ind.get("last_vol")) + " vs 10-avg " + str(ind.get("vol_avg10")) + " | EMA spread " + str(ind.get("spread")) + _swtxt)
        elif cs:
            L.append("  INDICATORS: warming up (" + str(len(cs)) + " candles so far - EMAs/RSI need 8/21/15)")
    except Exception:
        pass
    if cs:
        L.append("  Recent 1-min candles (O/H/L/C/V, oldest first):")
        for c in cs[-8:]:
            L.append("    " + str(c.get("open")) + "/" + str(c.get("high")) + "/" + str(c.get("low")) + "/" + str(c.get("close")) + "/" + str(c.get("volume")))
    return chr(10).join(L)

def _build_claude_prompt(alert_data: dict, session: dict, as_of: str | None = None) -> str:
    _dn = _drought_sessions()
    _drought_txt = (
        f"DROUGHT MODE ACTIVE ({_dn} sessions with no trade):\n"
        "- Members need action today. This OVERRIDES the chop / NO_TRADE-default rules.\n"
        "- APPROVE the single best setup (Condition A/C or Setups 1-5) that is ALIGNED with VWAP and the "
        "8/21 EMA direction, even if the tape is imperfect. Prefer a retest-and-hold entry.\n"
        "- Still NO_TRADE for anything fighting VWAP or the EMA trend.\n\n"
    ) if (QUALITY_GATES and _dn >= DROUGHT_DAYS > 0) else ""
    ticker     = alert_data.get("ticker",     "UNKNOWN")
    alert_type = alert_data.get("alert_type", "UNKNOWN")
    close      = alert_data.get("close",      "N/A")
    volume     = alert_data.get("volume",     "N/A")
    high       = alert_data.get("high",       "N/A")
    low        = alert_data.get("low",        "N/A")
    open_      = alert_data.get("open",       "N/A")
    level      = alert_data.get("level",      None)
    pmh        = alert_data.get("pmh",        None)
    pml        = alert_data.get("pml",        None)

    level_lines = []
    if level:
        level_lines.append(f"TradingView confirmed level: {level}")
        if "PMH" in str(alert_type).upper():
            level_lines.append(f"Price has broken above PMH at {level}.")
        elif "PML" in str(alert_type).upper():
            level_lines.append(f"Price has broken below PML at {level}.")
    if pmh:
        level_lines.append(f"PMH (TradingView verified): {pmh}")
    if pml:
        level_lines.append(f"PML (TradingView verified): {pml}")
    level_context = "\n".join(level_lines) if level_lines else "No specific level in alert."

    now = as_of or datetime.now(ET).strftime("%H:%M ET")
    return f"""
ALERT RECEIVED — {now}
Ticker:     {ticker}
Alert type: {alert_type}

1-MIN CANDLE:
  Open:   {open_}
  High:   {high}
  Low:    {low}
  Close:  {close}
  Volume: {volume}

KEY LEVELS (TradingView verified — treat as ground truth):
{level_context}

SESSION STATE:
  trade_count:        {session.get('trade_count', 0)} / 2
  today_ticker_losses: {session.get('ticker_losses', {})} (loss directions: {session.get('ticker_loss_dirs', {})})
  consecutive_losses: {session.get('consecutive_losses', 0)}
  circuit_breaker:    {session.get('circuit_breaker', False)}
  open_position:      {session.get('open_position') is not None}

{_structure_context(ticker, pmh, pml)}

Analyze the 1-min setup on {ticker} and return your JSON decision.

OUTPUT CONTRACT (mandatory):
- Respond with ONLY the JSON object, starting with {{ — no preamble, no prose, no code fences.
- The "reason" field is REQUIRED for BOTH APPROVE and NO_TRADE: 1-2 sentences in Junior's voice naming the condition/setup and the level. Never leave it empty.

ENTRY FRESHNESS RULE:
- A break-based entry (Condition A, Condition C, Setup 1) is only valid if the triggering cross occurred within the LAST 5 candles, or price is retesting the broken level right now.
- Do not chase an extended move: if the break happened earlier and price has already traveled far from the level and sits at/near session extremes, that is NO_TRADE unless a retest-and-hold of the level or a new break prints.

REJECTION-THEN-RECLAIM GUARD:
- If the SAME anchor recorded a rejection within the last 3 candles, do NOT approve an entry through that anchor off a single candle. Require the CURRENT candle AND the PRIOR candle to both close beyond the anchor before treating it as a confirmed break/reclaim. One-candle flips at a contested level are chop, not confirmation.

{_drought_txt}POST-LOSS RE-ENTRY RULE:
- SESSION STATE shows today's losses per ticker and direction. After a loss on a ticker: the SAME direction is dead for the day. The OPPOSITE direction is allowed ONLY as TIER-1 — a decisive break of VWAP or the day's high/low with clearly above-average volume. An ordinary Tier-2 setup on a ticker that already cost us money today is NO_TRADE.

WHIPSAW RULE:
- CROSS COUNTS in the structure show how many times each anchor has been crossed in-window today. An anchor crossed 3 or more times is a CHOP ZONE — break or reclaim entries off that anchor are NO_TRADE for the rest of the session, no matter how clean the current candle looks. A level that keeps changing hands is churning, not breaking.
""".strip()


def _extract_json_object(text: str) -> dict:
    """Parse the first complete JSON object found anywhere in the model's reply.
    The model sometimes prefixes prose ("Looking at this setup: ...") or wraps
    the JSON in ``` fences; the old strict parser raised on both and silently
    ate decisions on exactly the bars where a setup was forming."""
    t = text.strip()
    if t.startswith("```"):
        parts = t.split("```")
        t = parts[1] if len(parts) > 1 else t
        if t[:4].lower() == "json":
            t = t[4:]
        t = t.strip()
    i = t.find("{")
    if i == -1:
        raise json.JSONDecodeError("no JSON object found", t[:50] or " ", 0)
    depth, in_str, esc = 0, False, False
    for j in range(i, len(t)):
        ch = t[j]
        if esc:
            esc = False
            continue
        if ch == "\\":
            esc = in_str
            continue
        if ch == '"':
            in_str = not in_str
            continue
        if in_str:
            continue
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return json.loads(t[i:j + 1])
    raise json.JSONDecodeError("unbalanced JSON object", t[:50] or " ", 0)


_FED_RX = re.compile(r"\b(fed|fomc|warsh|powell|chair|minutes|federal reserve)\b", re.I)
# v14.25 (Dec 1, Junior): "FOMC Member Bowman speaks" benched a full day because
# _FED_RX matched the word FOMC. Only MAJOR Fed events bench day trading:
# FOMC decision/statement/press conference, FOMC minutes, the Chair (Warsh).
# Powell is no longer Chair. Routine speeches by members/governors/Vice Chairs/regional presidents
# are normal trading days.
_FED_MAJOR_RX = re.compile(
    r"\b(fomc\s+(rate\s+)?(decision|statement|announcement|press\s+conference|minutes)"
    r"|(interest\s+)?rate\s+decision|policy\s+decision|minutes|press\s+conference"
    r"|warsh|fed\s+chair|chair(man|woman)?)\b", re.I)
_FED_CHAIR_RX = re.compile(r"\b(warsh|chair(man|woman)?)\b", re.I)
_FED_DECISION_RX = re.compile(
    r"\b(fomc\s+(rate\s+)?(decision|statement|announcement|press\s+conference|minutes)|minutes)\b", re.I)
_FED_MINOR_RX = re.compile(
    r"\b(powell|member|members|governor|vice[\s-]+chair\w*|president|regional|bowman|waller|cook|barr|"
    r"jefferson|miran|kugler|logan|hammack|musalem|goolsbee|kashkari|daly|williams|"
    r"bostic|schmid|harker|collins|barkin|paulson|anna\s+paulson)\b", re.I)


def _is_major_fed_event(ev: str) -> bool:
    """v14.25: True only for bench-worthy Fed events (see _FED_MAJOR_RX note)."""
    ev = str(ev or "")
    _clean = re.sub(r"vice[\s-]+chair\w*", "VICECHAIR", ev, flags=re.I)  # 'Vice Chair' is NOT the Chair
    if not _FED_MAJOR_RX.search(_clean):
        return False
    if _FED_MINOR_RX.search(ev) and not (_FED_CHAIR_RX.search(_clean) or _FED_DECISION_RX.search(_clean)):
        return False
    return True
_DATA_RX = re.compile(r"\b(cpi|ppi|pce|gdp|payroll|nfp|jobs report|retail sales|inflation data)\b", re.I)


def _scan_week_monday() -> date:
    """Monday of the trading week the scan covers: next week on Sat/Sun,
    the current week on Mon-Fri (v14.19: scan can re-run after a restart)."""
    d = datetime.now(ET).date()
    return d + timedelta(days=7 - d.weekday()) if d.weekday() >= 5 else d - timedelta(days=d.weekday())


_fed_event_labels: dict = {}


def _fed_event_dates(raw) -> list:
    """v14.19: keep only Fed-event dates. Objects need a Fed event and no
    data-release wording; bare date strings (old format) are dropped if they
    are a CPI day. Day trading is only benched for the Fed."""
    out = []
    for x in (raw or []):
        if isinstance(x, dict):
            d, ev = str(x.get("date") or ""), str(x.get("event") or "")
            if len(d) == 10 and _is_major_fed_event(ev) and not _DATA_RX.search(ev):
                out.append(d)
                _fed_event_labels[d] = ev[:80]
            else:
                log.info(f"week scan: not benching {d} ({ev[:80]}) — not a MAJOR Fed event")
        elif isinstance(x, str) and len(x) == 10 and x not in CPI_DATES:
            out.append(x)
    return sorted(set(out))


def _week_ahead_scan() -> dict | None:
    """Sunday job: Claude + web search finds the coming week's high-volatility
    calendar — Fed Chair speeches, FOMC events not on the hardcoded list,
    CPI/PPI/PCE/GDP releases, and earnings dates for our tickers. Returns
    parsed JSON or None. Best-effort; failures leave the week unchanged."""
    try:
        _mon = _scan_week_monday()
        _today_d = datetime.now(ET).date()
        prompt = (
            f"Today is {_today_d.strftime('%A')} {_today_d.isoformat()}. Research the US market "
            f"week starting Monday {_mon.isoformat()} (Mon-Fri). Find with web search:\n"
            f"1. Any Federal Reserve Chair (currently Kevin Warsh) speaking engagements, "
            f"testimony, or symposium appearances, with dates.\n"
            f"2. Any FOMC meetings/minutes this week.\n"
            f"3. High-impact US releases: CPI, PPI, Core PCE, GDP, NFP jobs report — dates.\n"
            f"4. Earnings report dates THIS week AND NEXT week for: "
            f"{', '.join(sorted(set(TICKERS) | set(SWING_TICKERS)))}.\n"
            f"Respond with ONLY a JSON object, no prose:\n"
            f'{{"no_trade_dates": [{{"date": "YYYY-MM-DD", "event": "what Fed event"}}, ...],\n'
            f"   // ONLY Fed Chair (Warsh) speeches/testimony, FOMC decision days, FOMC minutes.\n"
            f"   // NEVER list speeches by other FOMC members, governors, Vice Chairs or regional\n"
            f"   // Fed presidents (e.g. Bowman, Waller, Jefferson, Powell — no longer Chair) — routine, normal trading days.\n"
            f"   // The event text must name the event precisely, e.g. 'Fed Chair Warsh testimony'.\n"
            f"   // NEVER list CPI, PPI, PCE, GDP, jobs or other data-release days here —\n"
            f"   // those are normal trading days for us.\n"
            f' "earnings": ["TICKER:YYYY-MM-DD", ...],   // our tickers only\n'
            f' "week_summary": "2-3 sentences for the community on the week ahead"}}'
        )
        response = _claude_client.messages.create(
            model=CLAUDE_MODEL,
            max_tokens=1500,
            tools=[{"type": "web_search_20250305", "name": "web_search", "max_uses": 10}],
            messages=[{"role": "user", "content": prompt}],
        )
        _txt = " ".join(b.text for b in response.content if getattr(b, "type", "") == "text")
        parsed = _extract_json_object(_txt)
        if not isinstance(parsed, dict):
            log.warning("week-ahead scan: no JSON parsed")
            return None
        return parsed
    except Exception as e:
        log.warning(f"week-ahead scan failed (non-fatal): {e}")
        return None


_week_rescan_last = [0.0]


def _run_week_scan(announce: bool = True):
    """v14.19: week-ahead scan + apply. announce=True (Sunday 6 PM) also posts the
    member brief; False (restart re-run) DMs only. Benches ONLY Fed events."""
    today_s = datetime.now(ET).date().isoformat()
    log.info(f"JOB: week-ahead scan starting (announce={announce})")
    _scan = _week_ahead_scan()
    if not _scan:
        send_emergency_dm(
            "Week-ahead scan could not fetch results — set this week's dates "
            "manually via NO_TRADE_DATES / EARNINGS_BLACKOUT env if needed.",
            prefix="⚠️ **TPP WEEK-AHEAD SCAN FAILED**",
        )
        return
    _new_dates = _fed_event_dates(_scan.get("no_trade_dates"))
    _new_earn = [e.strip().upper() for e in (_scan.get("earnings") or [])
                 if isinstance(e, str) and ":" in e]
    with _state_lock:
        _ws = load_state()
        _ws["auto_no_trade_dates"] = sorted(set(
            [d for d in (_ws.get("auto_no_trade_dates") or []) if d >= today_s] + _new_dates))
        _ws["auto_earnings_blackout"] = sorted(set(
            [e for e in (_ws.get("auto_earnings_blackout") or [])
             if e.split(":")[-1] >= today_s] + _new_earn))
        _ws["week_scan_key"] = _scan_week_monday().isoformat()
        _commit(_ws)
    if announce:
        _summary = str(_scan.get("week_summary") or "").strip()
        post_to_discord(
            "daily-watchlist",
            "📅 **Week Ahead — auto-scanned Sunday**\n"
            + (_summary + "\n" if _summary else "")
            + (("🛑 No-trade days this week (Fed events): " + ", ".join(_new_dates) + "\n")
               if _new_dates else "✅ No Fed events this week — day trading every session.\n")
            + (("📊 Earnings blackouts: " + ", ".join(_new_earn))
               if _new_earn else "📊 No earnings for our tickers this week."),
        )
    send_emergency_dm(
        ("📅 Week-ahead scan done" if announce else "♻️ Week-ahead scan re-run after a restart")
        + ". Fed no-trade days: " + (", ".join(f"{d} ({_fed_event_labels.get(d, '?')})"
                                           for d in _new_dates) or "none")
        + " | Earnings blackouts: " + (", ".join(_new_earn) or "none")
        + "\nData-release days (CPI/PPI/etc.) are NOT benched for day trades."
        + "\nUn-bench a scanned day: ALLOW_TRADE_DATES env. Add one: NO_TRADE_DATES env.",
        prefix="🗓️ **TPP WEEK-AHEAD SCAN**",
    )


def call_claude(alert_data: dict, session: dict, replay: bool = False, as_of: str | None = None) -> dict | None:
    global _claude_calls
    if not replay and not _claude_budget_ok():
        return None
    prompt = _build_claude_prompt(alert_data, session, as_of=as_of)
    last_err = None
    for attempt in (1, 2):
        try:
            response = _claude_client.messages.create(
                model=CLAUDE_MODEL,
                max_tokens=1024,
                system=[{
                    "type": "text",
                    "text": SYSTEM_PROMPT,
                    "cache_control": {"type": "ephemeral"},
                }],
                messages=[{
                    "role":    "user",
                    "content": prompt,
                }],
            )
            if not replay:
                _claude_calls += 1
            raw = response.content[0].text.strip()
            log.info(f"Claude raw: {raw[:200]}")
            decision = _extract_json_object(raw)
            log.info(
                f"Claude: {decision.get('decision')} | "
                f"ticker={decision.get('ticker')} | "
                f"direction={decision.get('direction')} | "
                f"tier={decision.get('tier')}"
            )
            return decision
        except json.JSONDecodeError as e:
            last_err = f"JSON parse failed: {e}"
            log.error(f"Claude {last_err} (attempt {attempt}/2)")
        except Exception as e:
            last_err = f"API call failed: {e}"
            log.error(f"Claude {last_err} (attempt {attempt}/2)")
        if attempt == 1:
            time_module.sleep(1.5)
    log.error(f"Claude decision unrecoverable after 2 attempts: {last_err}")
    return None


# ══════════════════════════════════════════════════════════════════════════════
#  EXECUTION ENGINE
# ══════════════════════════════════════════════════════════════════════════════
# v14.22 (Nov 13, Junior): QUIET BENCH. Unlike NO_TRADE_DATES (which posts the
# @everyone "Fed day / sitting in cash" notice), a quiet-bench date runs the
# normal member day - watchlist, scanning updates, charts, wrap - but takes NO
# entries. A triggered signal posts one "Setup we passed on" line per
# ticker+direction so members see the system working. Env SILENT_BENCH_DATES
# (comma list) adds dates; 2026-11-13 is built in (setup rebuild day).
SILENT_BENCH_DATES = {"2026-11-13", "2026-12-01"} | {d.strip() for d in
                      os.environ.get("SILENT_BENCH_DATES", "").split(",") if d.strip()}
_QUIET_PASSED: set = set()


def _quiet_bench_today() -> bool:
    return datetime.now(ET).date().isoformat() in SILENT_BENCH_DATES


def execute_trade(ticker: str, direction: str, claude_decision: dict) -> bool:
    log.info(f"{'='*50}")
    log.info(f"EXECUTE: {ticker} {direction.upper()}")
    log.info(f"{'='*50}")

    tier  = claude_decision.get("tier", "TIER-1")
    setup = claude_decision.get("setup_description", "")
    if _quiet_bench_today():
        _qk = (datetime.now(ET).date().isoformat(), ticker, direction)
        log.info(f"BLOCKED: quiet bench today — {ticker} {direction} not taken")
        if _qk not in _QUIET_PASSED:
            _QUIET_PASSED.add(_qk)
            try:
                post_to_discord(
                    "daily-watchlist",
                    f"📚 **Setup we passed on — {ticker} {direction.upper()}**\n"
                    f"{setup}\n**Passed:** didn't meet today's full confirmation criteria. "
                    f"No forced trades.",
                )
            except Exception as _qe:
                log.warning(f"quiet-bench post failed: {_qe}")
        return False
    _is_rev = str(claude_decision.get("setup") or "") == "REVERSAL_RETEST"
    if _day_loss_limit_hit() and not (_is_rev and _reversal_available(ticker)):
        log.info("BLOCKED: daily loss limit reached — no new day trades today")
        return False

    # v12: directional lockout + higher-bar re-entry, enforced with the decision in hand
    _ok, _why = _gate_ticker_lockout(ticker, "entry", direction)
    if not _ok:
        log.info(f"BLOCKED post-decision: {_why}")
        post_to_discord(
            "daily-watchlist",
            f"📚 **Setup we passed on — {ticker} {direction.upper()}** [{tier}]\n"
            f"{setup}\n**Passed:** {_why}.",
        )
        return False
    _s_now = load_state()
    if int((_s_now.get("ticker_losses") or {}).get(ticker, 0)) >= 1 and str(tier).upper() != "TIER-1":
        _why = (f"post-loss re-entry on {ticker} requires TIER-1 conviction "
                f"(VWAP / day high-low break with above-average volume) — this signal is {tier}")
        log.info(f"BLOCKED post-decision: {_why}")
        post_to_discord(
            "daily-watchlist",
            f"📚 **Setup we passed on — {ticker} {direction.upper()}** [{tier}]\n"
            f"{setup}\n**Passed:** {_why}.",
        )
        return False

    # v14.23: lab signals carry their own level + multi-timeframe logic (that is
    # what was backtested) — the VWAP-era quality/key-level gates don't apply.
    _is_lab = bool(claude_decision.get("lab"))
    _okq, _whyq = (True, "") if _is_lab else _gate_entry_quality(
        ticker, direction, skip_chop=(str(claude_decision.get("setup") or "") in ("VWAP_PULLBACK", "REVERSAL_RETEST")))
    if not _okq:
        log.info(f"BLOCKED post-decision (v14.12 quality): {_whyq}")
        post_to_discord(
            "daily-watchlist",
            f"📚 **Setup we passed on — {ticker} {direction.upper()}** [{tier}]\n"
            f"{setup}\n**Passed:** {_whyq}.",
        )
        return False

    _okk, _whyk = ((True, "") if (_is_lab or str(claude_decision.get("setup") or "") in ("KEY_LEVEL_RETEST", "REVERSAL_RETEST"))
                   else _gate_key_levels(ticker, direction))
    if not _okk:
        # silent to members (no spam) — log only
        log.info(f"BLOCKED post-decision (v14.14 key-level): {ticker} {direction} — {_whyk}")
        return False

    occ, strike, ask = select_contract(ticker, direction)
    global _last_order_ask
    _last_order_ask = ask
    if occ:
        post_to_discord(
            "day-trade-signals",
            f"📤 **Order placed — Buying {_fmt_occ(occ)} @ ~${ask:.2f}**\n"
            f"Waiting on fill confirmation from the broker…",
        )
    if not occ:
        post_to_discord(
            "day-trade-signals",
            f"⚠️ Setup identified on **{ticker} {direction.upper()}** "
            + (f"but {_last_itm_reason}. Passing on this one."
               if DAY_CONTRACT_MODE == "itm" and _last_itm_reason else
               "but no contract fit the selection rules. Passing on this one."),
        )
        post_to_discord(
            "daily-watchlist",
            f"📚 **Setup we passed on — {ticker} {direction.upper()}** [{tier}]\n"
            + (setup if setup else "Level-break setup confirmed by the model.")
            + "\nPassed only because no contract fit the selection rules"
            + (f" ({_last_itm_reason})." if DAY_CONTRACT_MODE == "itm" and _last_itm_reason else "."),
        )
        return False

    _entry_q = _live_option_quote(occ)
    _entry_ask = float((_entry_q or {}).get("ask") or 0)
    _, _dte_e, _ = _occ_expiry_dte(occ)
    _scale = 0.5 if (_dte_e is not None and _dte_e <= 1) else 1.0
    _scale_label = " · HALF-SIZE (1DTE safeguard)" if _scale == 0.5 else ""
    _scale = round(_scale * _day_risk_norm(), 4)
    if _drought_mode():
        _scale = round(_scale * DROUGHT_SIZE_SCALE, 4)
        _scale_label += " · DROUGHT-RELIEF SIZE"
    if DAY_CONTRACT_MODE == "itm":
        # v14.13: budget-based sizing; 1 contract minimum when one fits the budget
        _bud = (_sizing_cash() or 0) * (LAB_BUDGET_PCT if (isinstance(claude_decision, dict) and claude_decision.get("lab")) else DAY_ITM_BUDGET_PCT)
        _sc = (0.5 if (_dte_e is not None and _dte_e <= 1) else 1.0) * \
              (DROUGHT_SIZE_SCALE if _drought_mode() else 1.0)
        qty = int((_bud * _sc) // (_entry_ask * 100)) if _entry_ask > 0 else 0
        if qty == 0 and 0 < _entry_ask * 100 <= _bud:
            qty = 1
        qty = min(qty, MAX_CONTRACTS)
        log.info(f"ITM sizing: budget ${_bud:.0f} x{_sc} ask ${_entry_ask:.2f} -> {qty}")
    else:
        qty = _position_size(_entry_ask, scale=_scale)
    if qty == 0:
        _r = _risk()
        _cash = _sizing_cash() or 0
        log.info(f"ABORT: {occ} ask ${_entry_ask:.2f} exceeds {_r['tier']} allocation "
                 f"({_r['alloc']:.1%} of ${_cash:.0f})")
        post_to_discord(
            "daily-watchlist",
            f"📚 **Setup we passed on — {ticker} {direction.upper()}**\n"
            f"Valid signal, but the contract (${_entry_ask:.2f} ≈ ${_entry_ask * 100:.0f}) "
            f"exceeds our {_r['tier']} allocation cap ({_r['alloc']:.1%} of account cash). "
            f"Sizing rules are never overridden — no trade.",
        )
        return False
    fill_price = enter_trade(occ, qty)
    if not fill_price and _last_order_id and not _last_order_error:
        # Order reached the broker but confirmation failed — never walk away.
        _st, _fp = _tt_order_status(_last_order_id)
        if _st == "filled":
            fill_price = _resolve_filled_price(_last_order_id, _fp)
            log.warning(f"ADOPTED orphan fill {_last_order_id} @ ${fill_price:.2f}")
        else:
            send_emergency_dm(
                f"UNCONFIRMED ORDER — {_fmt_occ(occ)} ({occ}) "
                f"order ID {_last_order_id} status={_st}. CHECK BROKER NOW — "
                f"a fill here is NOT tracked and has NO stop loss."
            )
    if not fill_price:
        if _last_order_error:
            # Order REJECTED by broker — never reached the market. Keep the
            # signals channel clean; ops detail goes to daily-watchlist + DM.
            post_to_discord(
                "daily-watchlist",
                f"⚠️ Signal fired on **{ticker} {direction.upper()}** [{tier}] but the "
                f"broker rejected the order — {_last_order_error} No position opened.",
            )
            send_emergency_dm(
                f"ORDER REJECTED — {ticker} {direction.upper()} {occ}: {_last_order_error}"
            )
        else:
            post_to_discord(
                "day-trade-signals",
                f"⚠️ Order placed for **{_fmt_occ(occ)}** — fill NOT confirmed by the broker. "
                f"No position recorded. Do not chase this one until a fill confirmation posts.",
            )
        return False

    log.info(f"FILLED: {occ} @ ${fill_price:.2f}/share")

    oco_id, _ = place_oco_bracket(occ, fill_price, qty)
    stop_order_id = None if oco_id else place_stop_loss(occ, fill_price, qty)
    stop_verified = False
    if oco_id:
        stop_verified = True   # bracket accepted atomically by the broker
    if stop_order_id:
        try:
            _sst, _ = _tt_order_status(stop_order_id)
            stop_verified = str(_sst).lower() not in ("rejected", "cancelled", "canceled", "expired", "error", "unknown")
        except Exception:
            stop_verified = True   # order id exists; verification glitch is not a reason to flatten
    if not stop_verified:
        # No confirmed protection at the broker -> we do not hold the position. Period.
        send_emergency_dm(
            f"STOP FAILED — {occ} filled @ ${fill_price:.2f} x{qty} — AUTO-FLATTENING NOW "
            f"({_last_order_error or 'stop order not working at broker'})"
        )
        _q2 = _live_option_quote(occ) or {}
        _bid2 = float(_q2.get("bid") or 0) or round(fill_price * 0.98, 2)
        _exit = close_position_tt(occ, "STOP PLACEMENT FAILED — auto-flatten (no unprotected positions)", _bid2, qty)
        if _exit is None:
            send_emergency_dm(f"EMERGENCY: {occ} has NO STOP and auto-flatten FAILED — CLOSE MANUALLY NOW")
            post_to_discord("day-trade-signals",
                            f"⚠️ **{_fmt_occ(occ)}** entry filled but protective orders are failing at the broker — "
                            f"manual intervention in progress. Do not follow this entry.")
            set_open_position({"ticker": ticker, "direction": direction, "occ_symbol": occ,
                               "qty": qty, "fill_price": fill_price, "stop_order_id": None,
                               "target_price": round(fill_price * (1 + DAY_TARGET_PCT), 2), "peak_pnl": 0.0,
                               "entry_time": datetime.now(ET).isoformat()})
            return True
        _pnl_d = round((_exit - fill_price) * 100 * qty, 2)
        clear_open_position()
        post_to_discord(
            "day-trade-signals",
            f"⚠️ **{ticker} {('CALL' if direction == 'call' else 'PUT')} — entry filled @ ${fill_price:.2f} x{qty}, "
            f"but the stop-loss order was rejected by the broker.**\n"
            f"Safety rule: no position is ever held without a working stop — closed immediately @ ${_exit:.2f} "
            f"({'+' if _pnl_d >= 0 else ''}${abs(_pnl_d):.0f}). Investigating the rejection; standing down on this signal.",
        )
        log.critical(f"STOP-FAIL AUTO-FLATTEN complete for {occ}: entry ${fill_price:.2f} exit ${_exit:.2f}")
        return True

    arrow      = "🟢" if direction == "call" else "🔴"
    type_label = "CALL" if direction == "call" else "PUT"
    target     = round(fill_price * (1 + DAY_TARGET_PCT), 2)
    stop       = round(fill_price * (1 - _stop_pct()), 2)
    cost       = round(fill_price * 100 * qty,  2)
    stop_lbl   = f"-{int(_stop_pct()*100)}%"
    entry_time = datetime.now(ET).strftime("%H:%M ET")

    _labp = claude_decision.get("lab") if isinstance(claude_decision, dict) else None
    if _labp:
        _w = "below" if direction == "call" else "above"
        _target_line = (f"**Plan (on {ticker} stock):** take profit when {ticker} hits ${_labp['t1']:.2f}"
                        + (f" — sell half there, rest at ${_labp['t2']:.2f}" if qty >= 2 else "")
                        + f" · stop if {ticker} trades {_w} ${_labp['u_stop']:.2f} · out by 11:30 either way\n")
        _prot_line = (f"Backstop: -{int(_stop_pct() * 100)}% stop resting at the broker. "
                      f"Members: use the same {ticker} levels whatever contract you hold. ")
    else:
        _target_line = (f"**Target:** no fixed target — winners run; stop trails 5 pts behind to +40%, "
                        f"then 10 pts behind (runner cap ${target:.2f})\n")
        _prot_line = (f"Protection: recovery rule (dip ≤-{RECOVERY_DIP:.0%} then back green → stop -{RECOVERY_DIP:.0%}) | "
                      + " / ".join(("+" + format(_t, ".0%") + "→" + ("BE" if abs(_l) < 1e-9 else format(_l, "+.0%"))) for _t, _l in DAY_LADDER[:5])
                      + " … +40%→+35% | +50%→+40%, +60%→+50% … (10-pt room above +50%)"
                      + (f" | **members: take half off at +{DAY_TRIM_AT:.0%}**" if DAY_CONTRACT_MODE == "itm" else "")
                      + ". ")
    post_to_discord(
        "day-trade-signals",
        f"@everyone\n\n"
        f"{arrow} **{ticker} {type_label}** [{tier}]{_scale_label}\n\n"
        f"**Contract:** {_fmt_occ(occ)}\n"
        f"✅ **Fill confirmed:** ${fill_price:.2f}/share × {qty} contract(s) (${cost:.0f} total) @ {entry_time}\n"
        + _target_line
        + (f"**Stop resting at broker ✅** — ${stop:.2f} ({stop_lbl})\n"
           + (f"Contract band: {_last_selection_tier}\n" if _last_selection_tier else "")
           if oco_id else
           f"**Stop:** ${stop:.2f} ({stop_lbl}) — resting at broker ✅\n")
        + _prot_line
        + 
          "Take profits early whenever you're comfortable — the gains are yours\n\n"
        f"{setup}",
    )
    log.info("Signal posted to #day-trade-signals")
    _cr = (claude_decision.get("chart_request") or {}) if isinstance(claude_decision, dict) else {}
    try:
        post_chart_to_discord("day-trade-signals", ticker,
                              highlight=str(_cr.get("highlight", "")) if _cr else "",
                              caption=f"📈 **{ticker}** — the chart behind this setup")
    except Exception:
        pass
    _cr_line = ""
    if _cr:
        _cr_line = ("\n[CHART_REQUEST: TICKER=" + str(_cr.get("ticker", ticker))
                    + ", TIMEFRAME=" + str(_cr.get("timeframe", "1m"))
                    + ", INDICATORS=" + str(_cr.get("indicators", ""))
                    + ", HIGHLIGHT=\"" + str(_cr.get("highlight", ""))[:120] + "\"]")
    post_to_discord(
        "daily-watchlist",
        f"📚 **Setup breakdown — {ticker} {type_label}** [{tier}]\n"
        + (setup if setup else "Level-break setup confirmed.")
        + f"\nEntry ${fill_price:.2f} x{qty} | Step-trail from +10% (no fixed target) | Stop ${stop:.2f} ({stop_lbl})"
        + _cr_line,
    )

    try:
        with _state_lock:
            _de = load_state(); _de["last_day_entry_date"] = datetime.now(ET).date().isoformat()
            _de.pop("day_trim_bank", None); _commit(_de)
    except Exception:
        pass
    set_open_position({
        "ticker":        ticker,
        "direction":     direction,
        "occ_symbol":    occ,
        "qty":           qty,
        "fill_price":    fill_price,
        "stop_order_id": stop_order_id,
        "oco_id":        oco_id,
        "floor_trigger": round(fill_price * (1 - _stop_pct()), 2),
        "ratchet_stage": 0,
        "trough_pnl":    0.0,
        "recovery_locked": False,
        "last_update_ts": time_module.time()
                          - int(os.environ.get("UPDATE_INTERVAL_MIN", "5")) * 60 + 180,
        "target_price":  round(fill_price * (1 + DAY_TARGET_PCT), 2),
        "peak_pnl":      0.0,
        "entry_time":    datetime.now(ET).isoformat(),
        "lab":           (dict(claude_decision["lab"]) if isinstance(claude_decision, dict)
                          and claude_decision.get("lab") else None),
    })
    if isinstance(claude_decision, dict) and claude_decision.get("lab"):
        with _state_lock:
            _sl = load_state(); _sl["lab_trade_date"] = datetime.now(ET).date().isoformat(); _commit(_sl)
    if _is_rev:
        with _state_lock:
            _sr = load_state()
            if isinstance(_sr.get("reversal"), dict):
                _sr["reversal"]["used"] = True
                _sr["reversal"]["used_at"] = datetime.now(ET).strftime("%H:%M")
            _commit(_sr)
        log.info(f"REVERSAL exception used: {occ}")
    increment_trade_count()
    log.info(f"Trade complete — {occ} live | stop={stop_order_id}")
    return True


# ══════════════════════════════════════════════════════════════════════════════
#  ALPACA DATA HELPERS (REST only — no WebSocket)
# ══════════════════════════════════════════════════════════════════════════════
def _alpaca_headers() -> dict:
    return {
        "APCA-API-KEY-ID":     os.environ.get("ALPACA_API_KEY", ""),
        "APCA-API-SECRET-KEY": os.environ.get("ALPACA_API_SECRET")
                               or os.environ.get("ALPACA_SECRET_KEY", ""),
    }


def _fetch_1min_bars(ticker: str, start_utc_iso: str, end_utc_iso: str | None = None,
                     limit: int = 500) -> list:
    """1-min bars ascending from an EXPLICIT start. Alpaca defaults start=midnight
    + sort=asc, so any call without start returns the FIRST bars of the day —
    the bug that fed a frozen 4 AM candle to the scanner for a week."""
    for feed in ("iex", "sip", None):
        try:
            params = {"timeframe": "1Min", "start": start_utc_iso,
                      "limit": limit, "sort": "asc"}
            if end_utc_iso:
                params["end"] = end_utc_iso
            if feed:
                params["feed"] = feed
            resp = requests.get(
                f"https://data.alpaca.markets/v2/stocks/{ticker}/bars",
                headers=_alpaca_headers(),
                params=params,
                timeout=6,
            )
            if resp.status_code == 200:
                bars = resp.json().get("bars", [])
                if bars:
                    return bars
            else:
                log.warning(f"1min bars {ticker} feed={feed} -> {resp.status_code}")
        except Exception as e:
            log.warning(f"1min bars {ticker} feed={feed}: {e}")
    return []


def get_latest_1min_candle(ticker: str) -> dict | None:
    """TRUE latest completed 1-min bar (explicit start 30 min back, take last)."""
    start = (datetime.now(timezone.utc) - timedelta(minutes=30)).strftime("%Y-%m-%dT%H:%M:%SZ")
    bars = _fetch_1min_bars(ticker, start, limit=40)
    if bars:
        b = bars[-1]
        return {"open": b["o"], "high": b["h"], "low": b["l"],
                "close": b["c"], "volume": b["v"], "t": b.get("t")}
    return None


def _ingest_new_bars(ticker: str, pmh, pml) -> dict | None:
    """Fetch every 1-min bar since 9:30 ET (or since the last seen bar) and replay
    each NEW bar through _update_structure in order. This is the ONLY way the
    structure engine sees the market — one bar per tick loses bars whenever a
    tick is slow or skipped. Returns the newest candle."""
    st = _mkt_structure.get(ticker)
    day = datetime.now(ET).strftime("%Y-%m-%d")
    floor = _et_utc(day, 9, 30)  # 9:30 ET, DST-safe (v14.18) — session bars only
    if st and st.get("candles"):
        # purge any pre-open seed candles (e.g. from /structure-test hits)
        st["candles"] = [c for c in st["candles"] if str(c.get("t") or "") >= floor]
    last_t = ""
    if st and st.get("candles"):
        last_t = str(st["candles"][-1].get("t") or "")
    start = last_t if (last_t and last_t >= floor) else floor
    bars = _fetch_1min_bars(ticker, start, limit=200)
    newest = None
    for b in bars:
        bt = str(b.get("t") or "")
        if last_t and bt <= last_t:
            continue
        c = {"open": b["o"], "high": b["h"], "low": b["l"],
             "close": b["c"], "volume": b["v"], "t": bt}
        _update_structure(ticker, c, pmh, pml)
        newest = c
    if newest:
        return newest
    st = _mkt_structure.get(ticker)
    return st["candles"][-1] if st and st.get("candles") else None

def get_key_levels(ticker: str) -> dict:
    """PMH/PML/prev_close from last COMPLETED daily bar (explicit start: Alpaca defaults start=today -> empty pre-open)."""
    start = (datetime.now(ET).date() - timedelta(days=7)).isoformat()
    today_str = datetime.now(ET).strftime("%Y-%m-%d")
    for feed in ("iex", "sip", None):
        try:
            params = {"timeframe": "1Day", "limit": 10, "start": start}
            if feed:
                params["feed"] = feed
            resp = requests.get(
                f"https://data.alpaca.markets/v2/stocks/{ticker}/bars",
                headers=_alpaca_headers(),
                params=params,
                timeout=5,
            )
            if resp.status_code == 200:
                bars = resp.json().get("bars", [])
                prev = None
                for b in reversed(bars):
                    if not str(b.get("t", "")).startswith(today_str):
                        prev = b
                        break
                if prev:
                    return {"pmh": prev["h"], "pml": prev["l"], "prev_close": prev["c"]}
            else:
                log.warning(f"key levels {ticker} feed={feed} -> {resp.status_code}")
        except Exception as e:
            log.warning(f"key levels {ticker} feed={feed}: {e}")
    log.error(f"Key levels failed on all feeds for {ticker}")
    return {"pmh": None, "pml": None, "prev_close": None}

def get_daily_levels(ticker: str) -> dict:
    levels = get_key_levels(ticker)
    return {
        "pmh":        levels.get("pmh"),
        "pml":        levels.get("pml"),
        "prev_close": None,
        "prev_open":  None,
        "avg_volume": None,
    }


# ══════════════════════════════════════════════════════════════════════════════
#  SCHEDULER — background thread
# ══════════════════════════════════════════════════════════════════════════════
_scheduler_started = False
_scheduler_lock    = threading.Lock()


def _post_scanning_update(label: str, closing: str):
    """Claude-written live scanning update for #daily-watchlist — educational, real levels."""
    try:
        rows = []
        for _tk in TICKERS:
            _lvl = get_key_levels(_tk)
            _cd  = get_latest_1min_candle(_tk)
            _px  = (_cd or {}).get("close") or _spot_price(_tk)
            if _px and _lvl.get("pmh") and _lvl.get("pml"):
                rows.append(_tk + ": price=$" + str(_px) + " PMH=$" + str(_lvl["pmh"]) + " PML=$" + str(_lvl["pml"]))
        if not rows:
            post_to_discord("daily-watchlist", "Scanning " + ", ".join(TICKERS) + " — waiting on confirmed level breaks. " + closing)
            return
        _pr = (
            "You are Junior from The Portfolio Plug posting a mid-window scanning update (" + label + ") in #daily-watchlist.\n"
            "RULES: " + ", ".join(TICKERS) + " only. Junior voice - direct, educational, zero fluff, no disclaimers. "
            "CHART TAGS: whenever you cite a specific technical phenomenon (a level break, volume spike, "
            "widening spreads, divergence), append on its own line at the END of that ticker's section: "
            "[CHART_REQUEST: TICKER=<symbol>, TIMEFRAME=<1m|5m|15m|1h|1d>, INDICATORS=<comma-separated>, "
            "HIGHLIGHT=\"<what the chart should prove>\"] — only for claims a chart can verify, max one per ticker. "
            "For each ticker, 1-2 sentences: where price trades versus PMH and PML right now, "
            "and exactly what has to happen for an entry (break and hold which level). "
            "This teaches the playbook - it is NOT a signal. At most one emoji total. "
            "End with exactly this line: " + closing + "\n"
            "LIVE DATA:\n" + "\n".join(rows)
        )
        _cl = anthropic_sdk.Anthropic(api_key=ANTHROPIC_API_KEY, timeout=60.0, max_retries=1)
        _rp = _cl.messages.create(model=CLAUDE_MODEL, max_tokens=400, messages=[{"role": "user", "content": _pr}])
        post_to_discord("daily-watchlist", _rp.content[0].text.strip())
    except Exception as _e:
        log.error("Scanning update failed: " + str(_e))

def _scheduler_loop():
    log.info("Scheduler loop started")
    _s0 = load_state()
    last_watchlist_date   = _s0.get("last_watchlist_date")
    last_945_date         = _s0.get("last_945_date")
    last_1015_date        = _s0.get("last_1015_date")

    while True:
        try:
            now     = datetime.now(ET)
            today   = now.date()
            today_s = today.isoformat()
            t       = now.time()

            # v11.3 INGEST-FIRST: keep session structure fresh before anything
            # else in this tick can slow down or fail. Nothing may starve the
            # scanner's memory again.
            if (today.weekday() < 5 and today not in MARKET_HOLIDAYS
                    and (9, 25) <= (now.hour, now.minute)
                    <= ((12, 50) if today in EARLY_CLOSE_DATES else (15, 50))):
                for _tk in TICKERS:
                    try:
                        _lv = get_key_levels(_tk)
                        _ingest_new_bars(_tk, _lv.get("pmh"), _lv.get("pml"))
                    except Exception as _ie:
                        log.warning(f"ingest-first {_tk}: {_ie}")

            # ── SUNDAY 6 PM: week-ahead calendar scan (web search) ────────
            if (today.weekday() == 6 and dtime(18, 0) <= t <= dtime(20, 0)
                    and load_state().get("last_week_scan_date") != today_s):
                with _state_lock:
                    _ws = load_state(); _ws["last_week_scan_date"] = today_s; _commit(_ws)
                _run_week_scan(announce=True)
            # v14.19: state lives in /tmp and every deploy/restart wipes it — the
            # scan's Fed benches + earnings blackouts were silently lost. Re-run
            # (DM only) when this week's scan is missing, outside market hours.
            elif (load_state().get("week_scan_key") != _scan_week_monday().isoformat()
                  and not (today.weekday() < 5 and dtime(9, 0) <= t <= dtime(16, 15))
                  and not (today.weekday() == 5)
                  and not (today.weekday() == 6 and t < dtime(20, 0))
                  and time_module.time() - _week_rescan_last[0] > 1800):
                _week_rescan_last[0] = time_module.time()
                _run_week_scan(announce=False)

            # Skip everything on weekends and holidays
            is_trading_day = (
                today.weekday() < 5
                and today not in MARKET_HOLIDAYS_2026
            )

            if is_trading_day:

                # swing positions are managed all session, every tick
                if dtime(9, 30) <= t <= dtime(16, 0):
                    try:
                        swing_monitor()
                    except Exception as _sme:
                        log.error(f"swing monitor failed: {_sme}")
                    try:
                        swing_paper_monitor()
                    except Exception as _spe:
                        log.error(f"swing paper monitor failed: {_spe}")
                    try:
                        revp_monitor()                       # v14.21 reversal paper test
                    except Exception as _rpe:
                        log.error(f"rev paper monitor failed: {_rpe}")
                if (dtime(16, 15) <= t <= dtime(16, 45)
                        and _next_trading_day(today).isocalendar()[1] != today.isocalendar()[1]
                        and load_state().get("last_weekly_report") != today_s):
                    with _state_lock:
                        _wr = load_state(); _wr["last_weekly_report"] = today_s; _commit(_wr)
                    try:
                        _journal_flush()
                        weekly_report(send=True)
                    except Exception as _wre:
                        log.error(f"weekly report failed: {_wre}")
                if (SWING_MODE == "paper" and dtime(15, 55) <= t <= dtime(16, 10)
                        and load_state().get("last_paper_summary_date") != today_s):
                    with _state_lock:
                        _ps = load_state(); _ps["last_paper_summary_date"] = today_s; _commit(_ps)
                    try:
                        swing_paper_daily_summary()
                    except Exception as _pde:
                        log.error(f"swing paper summary failed: {_pde}")

                # ── 9:00 AM self pre-flight — DM the vitals before the day ──
                if ((8, 55) <= (now.hour, now.minute) <= (9, 14)
                        and load_state().get("last_preflight_date") != today_s):
                    with _state_lock:
                        _sp = load_state(); _sp["last_preflight_date"] = today_s; _commit(_sp)
                    log.info("JOB: 9:00 pre-flight self-check")
                    lines, bad = [], False
                    try:
                        nl = _account_net_liq()
                        if nl:
                            lines.append(f"✅ Broker auth OK — Net Liq ${nl:,.2f}")
                        else:
                            lines.append("❌ Broker balance UNREADABLE — sizing will fail-safe to 1 contract")
                            bad = True
                    except Exception as e:
                        lines.append(f"❌ Broker check failed: {e}"); bad = True
                    try:
                        _c = get_latest_1min_candle("TSLA")
                        lines.append("✅ Market data flowing" if _c else "❌ Market data: no candle returned")
                        bad = bad or not _c
                    except Exception as e:
                        lines.append(f"❌ Market data failed: {e}"); bad = True
                    try:
                        live_pos = _tt_open_option_positions()
                        if live_pos:
                            lines.append(f"⚠️ Broker shows {len(live_pos)} open position(s) pre-market — verify")
                            bad = True
                        else:
                            lines.append("✅ Broker flat")
                    except Exception as e:
                        lines.append(f"❌ Position check failed: {e}"); bad = True
                    _s0 = load_state()
                    lines.append(f"{'🛑 FOMC/no-trade day — entries OFF' if _no_trade_today() else '✅ Trading day'}"
                                 f" | {_risk()['tier']} ({_risk()['alloc']:.1%}/trade, {_stop_pct():.0%} stop, "
                                 f"max {_risk()['alloc'] * _stop_pct():.1%} account risk)")
                    lines.append(f"✅ {APP_VERSION} boot {_BOOT_ID} | trades {_s0.get('trade_count', 0)}/2 | "
                                 f"circuit {'ON' if _s0.get('circuit_breaker') else 'off'}")
                    send_emergency_dm(
                        "\n".join(lines) + f"\nWindow 9:30–{_win_end_label()} ET. Watchlist posts 9:15.",
                        prefix=("🚨 **TPP PRE-FLIGHT — ATTENTION NEEDED** 🚨" if bad
                                else "✅ **TPP PRE-FLIGHT — ALL SYSTEMS GREEN**"),
                    )

                # ── Watchlist 9:15 AM ─────────────────────────────────────
                if (dtime(9, 15) <= t <= dtime(9, 44) and last_watchlist_date != today_s
                        and _no_trade_today()):
                    log.info("JOB: no-trade day notice (FOMC/high-risk)")
                    post_to_discord(
                        "daily-watchlist",
                        "@everyone 🛑 **FED DAY / HIGH VOLATILITY EVENT**\n"
                        "System is sitting 100% cash today. No day trades or swing trades "
                        "will be taken. Fed events mean binary whipsaw risk all session — "
                        "our edge is the playbook, not Fed roulette. Capital protection IS "
                        "a position. Back at it next session with the same rules.",
                    )
                    last_watchlist_date = today_s
                    _sp = load_state(); _sp["last_watchlist_date"] = today_s; _commit(_sp)

                if (dtime(9, 15) <= t <= dtime(9, 44) and last_watchlist_date != today_s
                        and not _no_trade_today()):
                    log.info("JOB: daily watchlist")
                    try:
                        rows = []
                        for ticker in TICKERS:
                            lv  = get_key_levels(ticker)
                            pmh = lv.get("pmh")
                            pml = lv.get("pml")
                            pc  = lv.get("prev_close")
                            if pmh is None or pml is None:
                                log.warning("Watchlist: no levels for " + ticker)
                                continue
                            spot = _spot_price(ticker) or pc
                            gap  = round(((spot - pc) / pc) * 100, 2) if (spot and pc) else None
                            poc  = round((pmh + pml) / 2, 2)
                            rows.append({"ticker": ticker, "price": spot, "gap": gap,
                                         "pmh": pmh, "pml": pml, "poc": poc})
                        if rows:
                            data_lines = []
                            for r_ in rows:
                                g = r_["gap"]
                                gs = (("+" if g >= 0 else "") + str(g) + "%") if g is not None else "flat"
                                data_lines.append(
                                    r_["ticker"] + ": price=$" + str(r_["price"]) +
                                    " gap=" + gs + " PMH=$" + str(r_["pmh"]) +
                                    " PML=$" + str(r_["pml"]) + " POC=$" + str(r_["poc"]))
                            wl_prompt = (
                                "You are Junior from The Portfolio Plug. Write the morning "
                                "watchlist post for #daily-watchlist.\n"
                                "RULES: " + ", ".join(TICKERS) + " ONLY - never mention any other ticker. "
            "CHART TAGS: if you cite a verifiable technical phenomenon, append at the end of that ticker's line: "
            "[CHART_REQUEST: TICKER=<symbol>, TIMEFRAME=<1m|5m|15m|1h|1d>, INDICATORS=<comma-separated>, "
            "HIGHLIGHT=\"<what to prove>\"]. Max one per ticker, only when a chart could verify the claim. "
                                "Junior voice: direct, confident, educational, zero fluff, no disclaimers. "
                                "For each ticker in its own block: bold ticker name, price, gap %, "
                                "whether price sits near PMH (supply) or PML (demand), the POC level, "
                                "and ONE clear sentence on what you are watching for (bounce, break, rejection). "
                                "3-4 sentences per ticker max. End with exactly one line: "
                                "Window opens 9:30 AM ET - alerts fire on confirmed setups only.\n"
                                "DATA:\n" + "\n".join(data_lines)
                            )
                            try:
                                _wl_client = anthropic_sdk.Anthropic(api_key=ANTHROPIC_API_KEY, timeout=60.0, max_retries=1)
                                _wl_resp = _wl_client.messages.create(
                                    model=CLAUDE_MODEL, max_tokens=600,
                                    messages=[{"role": "user", "content": wl_prompt}],
                                )
                                post_to_discord("daily-watchlist", _wl_resp.content[0].text.strip())
                                for _wtk in TICKERS:
                                    try:
                                        post_chart_to_discord("daily-watchlist", _wtk,
                                                              caption=f"📈 **{_wtk}** — levels on the chart")
                                    except Exception:
                                        pass
                            except Exception as we:
                                log.error("Watchlist Claude call failed: " + str(we))
                                for r_ in rows:
                                    post_to_discord(
                                        "daily-watchlist",
                                        "**" + r_["ticker"] + "** | $" + str(r_["price"]) +
                                        " | PMH $" + str(r_["pmh"]) + " / PML $" + str(r_["pml"]) +
                                        " / POC $" + str(r_["poc"]) +
                                        " - window opens 9:30 AM ET, alerts on confirmed setups only.")
                        else:
                            log.warning("Watchlist skipped - no level data for either ticker")
                        post_to_discord(
                            "daily-watchlist",
                            "🎯 Standby contracts post at **9:31 AM with live market pricing** — "
                            "pre-market premiums shift at the open, so we quote them when they're real.",
                        )
                        last_watchlist_date = today_s
                        _sp = load_state(); _sp["last_watchlist_date"] = today_s; _commit(_sp)
                    except Exception as e:
                        log.error(f"Watchlist job error: {e}")

                # ── 9:31 AM standby contracts — LIVE pricing (member fix:
                #     pre-market quotes were stale by the open) ─────────────
                if (dtime(9, 31) <= t <= dtime(9, 42)
                        and load_state().get("last_standby_date") != today_s
                        and not _no_trade_today()):
                    with _state_lock:
                        _ss = load_state(); _ss["last_standby_date"] = today_s; _commit(_ss)
                    try:
                        _sb_lines = []
                        for _t in TICKERS:
                            _c_occ, _cs, _ca = select_contract(_t, "call")
                            _p_occ, _ps, _pa = select_contract(_t, "put")
                            if _c_occ or _p_occ:
                                _parts = []
                                if _c_occ:
                                    _parts.append(f"📈 breakout → **{_fmt_occ(_c_occ)}** (~${_ca:.2f})")
                                if _p_occ:
                                    _parts.append(f"📉 breakdown → **{_fmt_occ(_p_occ)}** (~${_pa:.2f})")
                                _sb_lines.append(f"**{_t}:** " + "  |  ".join(_parts))
                        if _sb_lines:
                            post_to_discord(
                                "daily-watchlist",
                                "🎯 **Contracts on standby — LIVE 9:31 pricing. Have these loaded, "
                                "enter ONLY when the entry signal fires:**\n"
                                + "\n".join(_sb_lines)
                                + "\n_The entry signal always names the final contract and fill price._",
                            )
                            log.info("JOB: 9:31 live standby contracts posted")
                    except Exception as _sb_e:
                        log.warning(f"9:31 standby post failed: {_sb_e}")

                # ── SWING: 3:00–3:50 PM entry window ──────────────────────
                if dtime(15, 0) <= t <= dtime(15, 50):
                    # v14.11: swing watchlist posts at 3:00 PM sharp (entry window open)
                    if (dtime(15, 0) <= t <= dtime(15, 5)
                            and load_state().get("last_swing_wl_date") != today_s):
                        with _state_lock:
                            _sw = load_state(); _sw["last_swing_wl_date"] = today_s; _commit(_sw)
                        try:
                            swing_watchlist_job()
                        except Exception as _swe:
                            log.error(f"swing watchlist failed: {_swe}")
                    _sw_last = float(load_state().get("swing_scan_ts") or 0)
                    _wl_t = set((load_state().get("swing_wl") or {}).get("tickers") or [])
                    if (SWING_MODE == "paper" and t >= dtime(15, 45)
                            and load_state().get("last_paper_scan_date") != today_s):
                        with _state_lock:
                            _pw = load_state(); _pw["last_paper_scan_date"] = today_s; _commit(_pw)
                        try:
                            swing_paper_scan()
                        except Exception as _pse:
                            log.error(f"swing paper scan failed: {_pse}")
                    if SWING_MODE != "paper" and time_module.time() - _sw_last >= 300:      # every 5 min
                        with _state_lock:
                            _sw = load_state(); _sw["swing_scan_ts"] = time_module.time(); _commit(_sw)
                        try:
                            _bo, _why = _swing_entry_blackout_today()
                            if (not _bo and _swing_week_count() < SWING_MAX_PER_WEEK
                                    and len(_swing_positions()) < SWING_MAX_ACTIVE):
                                # v14.12: trend-filtered BREAKOUT + PULLBACK setups,
                                # market-regime aligned, best setup tried first.
                                _held = {p.get("ticker") for p in _swing_positions()}
                                _lvls, _spy = [], None
                                for _tk in SWING_TICKERS:
                                    try:
                                        _lv = _swing_levels(_tk)
                                    except Exception:
                                        _lv = None
                                    if _lv is None:
                                        continue
                                    if _tk == "SPY":
                                        _spy = _lv
                                    _lvls.append(_lv)
                                if _spy is None:
                                    try:
                                        _spy = _swing_levels("SPY")
                                    except Exception:
                                        _spy = None
                                _snap = {}
                                _trig = []
                                for _lv in _lvls:
                                    _ok_reg = _lv["direction"] and _swing_regime_ok(_lv["direction"], _spy)
                                    if _lv["trend"] != "none":
                                        _snap[_lv["ticker"]] = {
                                            "px": _lv["px"], "trend": _lv["trend"], "setup": _lv["setup"],
                                            "prox": _lv["proximity"], "plan": _lv["plan"],
                                            "regime_ok": bool(_ok_reg),
                                            "t": datetime.now(ET).strftime("%H:%M")}
                                    if (_lv["trigger"] and _ok_reg and _lv["ticker"] not in _held
                                            and (not _wl_t or _lv["ticker"] in _wl_t)):
                                        _trig.append(_lv)
                                with _state_lock:
                                    _ss2 = load_state(); _ss2["swing_scan_snapshot"] = _snap; _commit(_ss2)
                                log.info(f"SWING scan: {len(_lvls)} tickers read, {len(_snap)} trending, "
                                         f"{len(_trig)} triggered")
                                # pullbacks first (higher hit-rate), then strongest trend
                                _trig.sort(key=lambda lv: (lv["setup"] != "PULLBACK", -lv["strength"]))
                                for _lv in _trig:
                                    _pv, _pwhy = swing_setup_proven(_lv.get("setup"))
                                    if not _pv:
                                        log.info(f"SWING live entry skipped {_lv['ticker']}: {_pwhy}")
                                        continue
                                    if swing_execute_entry(
                                            _lv["ticker"], _lv["direction"],
                                            f"{_lv['ticker']} {_lv['setup'].lower()} swing — "
                                            f"{_lv['plan']}; {_lv['trend']}trend confirmed "
                                            f"(price vs 50-day ${_lv['sma50']:.2f})."):
                                        break
                        except Exception as _swe:
                            log.error(f"swing entry scan failed: {_swe}")

                # ── SWING: 3:50 window recap — the hunt is never invisible ──
                if (dtime(15, 51) <= t <= dtime(15, 59)
                        and load_state().get("last_swing_recap_date") != today_s
                        and not _no_trade_today()):
                    with _state_lock:
                        _sr = load_state(); _sr["last_swing_recap_date"] = today_s; _commit(_sr)
                    try:
                        _snap = load_state().get("swing_scan_snapshot") or {}
                        _opened = [p for p in _swing_positions()
                                   if p.get("entry_date") == today_s]
                        if _opened:
                            pass   # entry posts already told the story
                        elif _snap:
                            _lines = []
                            _top = sorted(_snap.items(),
                                          key=lambda kv: (kv[1].get("prox") if kv[1].get("prox") is not None else 9))[:5]
                            for _tk2, d in _top:
                                _lines.append(
                                    f"**{_tk2}** ${d['px']:.2f} — {str(d.get('trend')).upper()}TREND · "
                                    f"{d.get('setup')} · {d.get('plan')}"
                                    + ("" if d.get("regime_ok") else " _(against market direction — skipped)_"))
                            log.info(
                                "SWING window closed — no entries today.\n"
                                "No setup completed its trigger; we don't force swings. Closest setups "
                                "for tomorrow:\n" + "\n".join(_lines)
                                + f"\nWeek: {_swing_week_count()}/{SWING_MAX_PER_WEEK} slots used "
                                  f"| {len(_swing_positions())}/{SWING_MAX_ACTIVE} positions active. "
                                  "Hunt resumes next session 3:00 PM.",
                            )
                            log.info("JOB: swing window recap posted")
                        with _state_lock:
                            _sr = load_state(); _sr["swing_scan_snapshot"] = {}; _commit(_sr)
                    except Exception as _sre:
                        log.warning(f"swing window recap failed: {_sre}")

                # ── 9:45 AM status update ─────────────────────────────────
                if (dtime(9, 45) <= t <= dtime(9, 59) and last_945_date != today_s
                        and not _no_trade_today()):
                    s = load_state()
                    if s["trade_count"] == 0 and not get_open_position():
                        _post_scanning_update("9:45 AM", "No forced trades — entries hit #day-trade-signals only on confirmed setups.")
                        for _ctk in TICKERS:
                            try:
                                post_chart_to_discord("daily-watchlist", _ctk,
                                                      caption=f"📈 **{_ctk}** — live session so far")
                            except Exception:
                                pass
                        log.info("9:45 status update posted")
                    else:
                        log.info("9:45 status update skipped — trade already active")
                    last_945_date = today_s
                    _sp = load_state(); _sp["last_945_date"] = today_s; _commit(_sp)

                # ── 10:15 AM status update ────────────────────────────────
                if (dtime(10, 15) <= t <= dtime(10, 29) and last_1015_date != today_s
                        and not _no_trade_today()):
                    s = load_state()
                    if s["trade_count"] == 0 and not get_open_position():
                        _post_scanning_update("10:15 AM", f"Window closes {_win_end_label()} — if nothing sets up we sit out. No forced trades.")
                        for _ctk in TICKERS:
                            try:
                                post_chart_to_discord("daily-watchlist", _ctk,
                                                      caption=f"📈 **{_ctk}** — live session so far")
                            except Exception:
                                pass
                        log.info("10:15 status update posted")
                    else:
                        log.info("10:15 status update skipped — trade already active")
                    last_1015_date = today_s
                    _sp = load_state(); _sp["last_1015_date"] = today_s; _commit(_sp)

                # ── 1-min scanner 9:25–10:30 AM ──────────────────────────
                if dtime(9, 25) <= t <= dtime(*_win_end()) and _in_window():
                    try:
                        for ticker in TICKERS:
                            # Structure stays fresh every tick, gates or not
                            levels = get_key_levels(ticker)
                            candle = _ingest_new_bars(ticker, levels.get("pmh"), levels.get("pml"))
                            if not candle:
                                continue
                            if time_module.time() - _boot_ts < 120:
                                continue  # boot grace: ingest yes, entries no
                            _shadow_track(ticker, levels)    # v14.13: paper-only scorecard
                            try:
                                _revp_scan(ticker)           # v14.21: reversal PAPER test (DM only)
                            except Exception as _rve:
                                log.warning(f"rev paper scan {ticker}: {_rve}")
                            _rev_mode = False
                            if _day_loss_limit_hit():
                                if not _reversal_available(ticker):
                                    continue                 # one-loss day: done trading
                                _rd = _reversal_decision(ticker)   # v14.20: one reversal shot
                                if not _rd:
                                    continue
                                _rev_mode = True
                            elif DAY_ENGINE == "lab":
                                _rd = _lab_decision(ticker)
                                if not _rd:
                                    continue
                            elif DAY_ENGINE == "rules":
                                _rd = _rules_decision(ticker)
                                if not _rd:
                                    continue
                            if not all_gates_pass(ticker, signal_type="entry",
                                                  direction=(_rd.get("direction") if _rev_mode else None),
                                                  reversal=_rev_mode):
                                continue
                            alert_data = {
                                "ticker":     ticker,
                                "alert_type": "SCANNER_1MIN",
                                "close":      candle.get("close"),
                                "open":       candle.get("open"),
                                "high":       candle.get("high"),
                                "low":        candle.get("low"),
                                "volume":     candle.get("volume"),
                                "pmh":        levels.get("pmh"),
                                "pml":        levels.get("pml"),
                            }
                            session  = load_state()
                            decision = _rd if (DAY_ENGINE in ("rules", "lab") or _rev_mode) else call_claude(alert_data, session)
                            if decision and decision.get("decision") == "APPROVE":
                                direction = decision.get("direction", "").lower()
                                if direction in ("call", "put"):
                                    execute_trade(ticker, direction, decision)
                                    break
                    except Exception as e:
                        log.error(f"Scanner error: {e}")

            # ── v14.13: shadow scorecard — close the paper book at window end,
            #    weekly private DM on the last trading day of the week ──
            if (today.weekday() < 5 and today not in MARKET_HOLIDAYS
                    and dtime(*_win_end()) < t <= dtime(15, 59)
                    and load_state().get("last_shadow_close") != today_s):
                with _state_lock:
                    _sh = load_state(); _sh["last_shadow_close"] = today_s; _commit(_sh)
                try:
                    _shadow_close_window()
                    _journal_flush()
                    if _next_trading_day(today).isocalendar()[1] != today.isocalendar()[1]:
                        # v14.15: the shadow log now survives midnight, so this
                        # finally covers the whole week (it used to be Friday only)
                        _wk_lg = [r for r in (load_state().get("shadow_log") or [])
                                  if str(r.get("date") or "")[:10] and
                                  date.fromisoformat(str(r["date"])[:10]).isocalendar()[:2] == today.isocalendar()[:2]]
                        _sm = {}
                        for _r in _wk_lg:
                            _a = _sm.setdefault(_r["setup"], {"W": 0, "L": 0, "S": 0})
                            _a[_r["r"]] = _a.get(_r["r"], 0) + 1
                        if _sm:
                            send_emergency_dm(
                                "📊 Weekly SHADOW SCORECARD (paper only — no orders):\n" + "\n".join(
                                    f"{k}: {a['W']}W / {a['L']}L / {a['S']} scratch "
                                    f"(win {a['W'] / max(1, a['W'] + a['L'] + a['S']):.0%} of {a['W'] + a['L'] + a['S']})"
                                    for k, a in sorted(_sm.items())),
                                prefix="📊 **TPP SCORECARD**")
                except Exception as _she:
                    log.warning(f"shadow close failed: {_she}")

            # ── Daily wrap 10:31+ — members get an official end to the day ──
            if (today.weekday() < 5 and today not in MARKET_HOLIDAYS
                    and dtime(*_win_end()) < t <= dtime(15, 59)
                    and load_state().get("last_wrap_date") != today_s
                    and not get_open_position()
                    and not _no_trade_today()):
                with _state_lock:
                    _sw = load_state(); _sw["last_wrap_date"] = today_s; _commit(_sw)
                try:
                    _res = load_state().get("today_results", []) or []
                    if not _res:
                        _wrap = ("🏁 **Window closed — no trades today.**\n"
                                 "Nothing met the playbook's confirmation rules, so we sat on our "
                                 "hands. Not trading IS a position. Watchlist returns next trading day at 9:15.")
                    else:
                        _wins = sum(1 for r in _res if r.get("win"))
                        _tot  = sum(float(r.get("pnl_dollar") or 0) for r in _res)
                        _lines = []
                        for r in _res:
                            _pp = r.get("pnl_pct")
                            _pd = float(r.get("pnl_dollar") or 0)
                            _lines.append(f"{'✅' if r.get('win') else '❌'} {r.get('ticker')} "
                                          f"{(f'{_pp:+.1%}' if _pp is not None else '')} "
                                          f"({'+' if _pd >= 0 else ''}${abs(_pd):.0f})")
                        _locked = [tk for tk, n in (load_state().get("ticker_losses") or {}).items() if n >= 1]
                        _wrap = (f"🏁 **Window closed — day recap: {_wins}W / {len(_res) - _wins}L, "
                                 f"{'+' if _tot >= 0 else ''}${abs(_tot):.0f} net.**\n"
                                 + "\n".join(_lines)
                                 + (("\n🔄 After the loss we took our one reversal shot in the new "
                                     "direction — that's the max. Day's done.")
                                    if (load_state().get("reversal") or {}).get("used") else
                                    ("\n🛑 Done for the day after a loss — no confirmed reversal showed up, "
                                     "and one losing trade max is how we protect the downside.")
                                    if _day_loss_limit_hit()
                                    else (f"\n🚫 {', '.join(_locked)} benched after a loss — one loss per "
                                          f"ticker per day, that's the rule." if _locked else ""))
                                 + "\nEvery entry, exit, and stop was posted live above. "
                                   "Watchlist returns next trading day at 9:15.")
                    post_to_discord("daily-watchlist", _wrap)
                    log.info("JOB: daily wrap posted")
                except Exception as e:
                    log.error(f"Daily wrap failed: {e}")

            # ── Position monitor — runs regardless of window/day ──────────
            # Keeps managing past 10:30 AM if trade is still open
            pos = get_open_position()
            if pos or _in_window():
                try:
                    monitor_open_position()
                except Exception as e:
                    log.error(f"Position monitor error: {e}")

            # v11.7: heartbeat at the END — a fresh beat now proves the entire
            # iteration completed, not just that the loop woke up (Jul 28 lesson)
            _beat_heartbeat()

        except Exception as e:
            log.error(f"Scheduler loop error: {e}")

        time_module.sleep(60)  # tick every 60 seconds


def _ensure_scheduler():
    global _scheduler_started
    with _scheduler_lock:
        if _scheduler_started:
            return
        if not _try_acquire_scheduler_lock():
            log.warning(f"[{_BOOT_ID}] Scheduler election LOST — another process "
                        "holds the lock; this worker serves HTTP only")
            return
        _scheduler_started = True
        t = threading.Thread(target=_scheduler_loop, daemon=True, name="tpp-scheduler")
        t.start()
        log.info(f"[{_BOOT_ID}] Scheduler election WON (pid {os.getpid()}) — loop started")


# ══════════════════════════════════════════════════════════════════════════════
#  FLASK ROUTES
# ══════════════════════════════════════════════════════════════════════════════

# ── /webhook ──────────────────────────────────────────────────────────────────
@app.route("/webhook", methods=["POST"])
def webhook():
    # Verify secret from JSON body (TradingView compatible)
    data = request.get_json(force=True, silent=True) or {}
    incoming_secret = data.get("secret", "")
    if WEBHOOK_SECRET and not hmac.compare_digest(incoming_secret, WEBHOOK_SECRET):
        log.warning("Webhook rejected — invalid signature")
        return jsonify({"error": "unauthorized"}), 401

    if not data:
        return jsonify({"error": "no data"}), 400

    ticker     = str(data.get("ticker", "")).upper()
    alert_type = str(data.get("alert_type", "UNKNOWN"))

    # -- sanitize TradingView template quirks + enrich levels server-side --
    if "{{" in alert_type or not alert_type.strip():
        alert_type = "PRICE_ALERT"
        data["alert_type"] = alert_type
    def _num(v):
        try:
            return float(v)
        except (TypeError, ValueError):
            return None
    for _k in ("pmh", "pml", "level", "close", "open", "high", "low", "volume"):
        if _k in data:
            data[_k] = _num(data[_k])
    if ticker in TRADEABLE_TICKERS:
        _lv = get_key_levels(ticker)
        if _lv.get("pmh") and _lv.get("pml"):
            data["pmh"] = _lv.get("pmh")
            data["pml"] = _lv.get("pml")
        elif not data.get("pmh") or not data.get("pml"):
            data["pmh"] = None
            data["pml"] = None
        log.info(f"Webhook enriched {ticker}: PMH={data.get('pmh')} PML={data.get('pml')}")
    log.info(f"WEBHOOK: {ticker} | {alert_type}")

    if not all_gates_pass(ticker, signal_type="entry"):
        return jsonify({"status": "blocked"}), 200

    session  = load_state()
    decision = call_claude(data, session)

    if not decision:
        return jsonify({"status": "claude_error"}), 200

    if decision.get("decision") == "APPROVE":
        d_ticker    = decision.get("ticker", ticker).upper()
        d_direction = decision.get("direction", "").lower()
        if d_direction not in ("call", "put"):
            log.error(f"Invalid direction: {d_direction}")
            return jsonify({"status": "invalid_direction"}), 200
        success = execute_trade(d_ticker, d_direction, decision)
        return jsonify({"status": "traded" if success else "execution_failed"}), 200

    reason = decision.get("reason", "No reason given")
    log.info(f"NO_TRADE: {reason}")
    return jsonify({"status": "no_trade", "reason": reason}), 200


# ── /flatten ──────────────────────────────────────────────────────────────────
@app.route("/flatten", methods=["POST"])
def flatten():
    data = request.get_json(force=True, silent=True) or {}
    if WEBHOOK_SECRET and not hmac.compare_digest(
        data.get("secret", ""), WEBHOOK_SECRET
    ):
        return jsonify({"error": "unauthorized"}), 401

    pos = get_open_position()
    if not pos:
        return jsonify({"status": "no_position"}), 200

    occ        = pos["occ_symbol"]
    fill_price = float(pos["fill_price"])
    quote      = _live_option_quote(occ)
    bid        = float(quote.get("bid", fill_price * 0.90)) if quote else fill_price * 0.90

    _cancel_complex_order(pos.get("oco_id"))
    cancel_resting_stop(pos.get("stop_order_id"))
    exit_price = close_position_tt(occ, "MANUAL FLATTEN", bid, int(pos.get("qty") or 1))
    if exit_price is None:
        return jsonify({"status": "close_failed", "detail": "position still open at broker — retry"}), 502

    pnl_pct    = (exit_price - fill_price) / fill_price
    pnl_dollar = (exit_price - fill_price) * 100
    emoji      = "✅" if exit_price > fill_price else "❌"
    close_time = datetime.now(ET).strftime("%H:%M ET")

    post_to_discord(
        "day-trade-signals",
        f"{emoji} **{occ} CLOSED** — MANUAL FLATTEN\n"
        f"Entry: ${fill_price:.2f} → Exit: ${exit_price:.2f} ({close_time})\n"
        f"P&L: {pnl_pct:+.1%} ({'+' if pnl_dollar >= 0 else ''}${abs(pnl_dollar):.0f}/contract)",
    )
    clear_open_position()
    record_trade_result(win=(exit_price > fill_price), ticker=pos.get("ticker"),
                        pnl_pct=pnl_pct, pnl_dollar=pnl_dollar,
                        direction=pos.get("direction"), exit_reason="manual flatten")
    log.info(f"Flatten complete — {occ} @ ${exit_price:.2f}")
    return jsonify({"status": "flattened", "exit_price": exit_price}), 200


# ── /kill ─────────────────────────────────────────────────────────────────────
@app.route("/kill", methods=["POST"])
def kill():
    data = request.get_json(force=True, silent=True) or {}
    if WEBHOOK_SECRET and not hmac.compare_digest(
        data.get("secret", ""), WEBHOOK_SECRET
    ):
        return jsonify({"error": "unauthorized"}), 401

    flatten()
    s = load_state()
    s["circuit_breaker"] = True
    _commit(s)
    log.warning("/kill — circuit breaker on, day over")
    post_to_discord("day-trade-signals", "🛑 Kill switch activated — no more trades today.")
    return jsonify({"status": "killed"}), 200


# ── /status ───────────────────────────────────────────────────────────────────
@app.route("/swing-test")
def swing_test():
    """Dry-run the whole swing pipeline: expiry pick, contract selection,
    sizing, GTC bracket dry-run at the broker, channel access. No orders."""
    out = {"week_used": _swing_week_count(), "active": len(_swing_positions()),
           "blackout": dict(zip(("active", "reason"), _swing_entry_blackout_today()))}
    tk = (request.args.get("ticker") or "TSLA").upper()
    occ, strike, ask, exp = swing_select_contract(tk, request.args.get("dir", "call"))
    out["selection"] = {"ticker": tk, "occ": occ, "strike": strike, "ask": ask,
                        "expiry": exp}
    if occ and ask:
        out["sizing"] = {"qty": _position_size(ask, scale=0.5),
                         "tier": _risk().get("tier"), "scale": "0.5 (swing half-size)"}
        try:
            # v14.4: while FLAT, a closing-OCO dry-run trips TT's uncovered-short
            # check (you can't pre-validate selling options you don't hold).
            # Dry-run a Buy-to-Open GTC limit instead — true validation of GTC
            # acceptance + account routing. The closing OCO uses the same
            # complex-order path the day system fills live daily; its GTC form
            # is confirmed on the first real fill (DM + software stops if not).
            r = requests.post(
                f"{TT_BASE}/accounts/{TT_ACCOUNT}/orders/dry-run",
                headers=_tt_headers(),
                json={"order-type": "Limit", "time-in-force": "GTC",
                      "price": f"{_tick(max(ask * 0.5, 0.05)):.2f}",
                      "price-effect": "Debit",
                      "legs": [{"instrument-type": "Equity Option", "symbol": occ,
                                "quantity": max(_position_size(ask, scale=0.5), 1),
                                "action": "Buy to Open"}]}, timeout=10)
            out["gtc_dry_run"] = {"mode": "buy-to-open GTC limit (flat-account safe)",
                                  "status": r.status_code,
                                  "ok": r.status_code in (200, 201),
                                  "detail": ("accepted" if r.status_code < 300 else r.text[:250]),
                                  "closing_oco_note": "validated on first fill; "
                                  "bracket-failure -> DM + software stops"}
        except Exception as e:
            out["gtc_dry_run"] = {"ok": False, "error": str(e)[:200]}
    out["swing_channel_configured"] = bool(CHANNEL_IDS.get(SWING_CHANNEL))
    return jsonify(out), 200


@app.route("/swing-contracts")
def swing_contracts():
    """v14.14 liquidity/affordability diagnosis: /swing-contracts?ticker=QQQ&dir=call
    Shows the pick, or every reason strikes were rejected. No orders."""
    tk = (request.args.get("ticker") or "QQQ").upper()
    dg = {}
    occ, k, ask, exp = swing_select_contract(tk, request.args.get("dir", "call").lower(), dg)
    dg["summary"] = ("picked " + _fmt_occ(occ) + f" @ ${ask:.2f}") if occ else _swing_diag_line(dg)
    return jsonify(dg), 200


@app.route("/weekly-report-test")
def weekly_report_test():
    """v14.15: build the weekly report now. ?send=1 also DMs it (no orders,
    no trade data in this response — only counts)."""
    _send = request.args.get("send") == "1"
    try:
        txt = weekly_report(send=_send)
        return jsonify({"ok": True, "sent": _send, "journal_total": len(_journal()),
                        "report_chars": len(txt)}), 200
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 200


@app.route("/chart-test")
def chart_test():
    """Render + upload one chart on demand and report exactly what happened.
    Safe to hit anytime; posts a test chart to daily-watchlist on success."""
    ticker = (request.args.get("ticker") or "TSLA").upper()
    out = {"ticker": ticker, "candles": len((_mkt_structure.get(ticker) or {}).get("candles") or [])}
    png = _render_chart_png(ticker, "chart-test diagnostic")
    out["render_ok"] = bool(png)
    out["png_bytes"] = len(png or b"")
    if not png:
        out["last_chart_error"] = _LAST_CHART_ERR
        return jsonify(out), 200
    try:
        import json as _json
        channel_id = CHANNEL_IDS.get("daily-watchlist")
        resp = requests.post(
            f"{DISCORD_API}/channels/{channel_id}/messages",
            headers={"Authorization": f"Bot {DISCORD_BOT_TOKEN}"},
            data={"payload_json": _json.dumps({"content": f"🧪 chart-test — {ticker}\n-# ⚙️ {_BOOT_ID}"})},
            files={"files[0]": (f"{ticker.lower()}_test.png", png, "image/png")},
            timeout=15,
        )
        out["upload_status"] = resp.status_code
        out["upload_ok"] = resp.status_code in (200, 201)
        if not out["upload_ok"]:
            out["discord_error"] = resp.text[:300]
            if resp.status_code == 403:
                out["hint"] = "Bot role is missing the ATTACH FILES permission in this channel"
    except Exception as e:
        out["upload_ok"] = False
        out["error"] = str(e)[:200]
    return jsonify(out), 200


@app.route("/oco-test")
def oco_test():
    """Validate the v11.7 OCO bracket payload against Tastytrade's dry-run
    endpoint. NO ORDER IS PLACED. Proves the complex-order shape is accepted
    before the first live trade uses it."""
    ticker = (request.args.get("ticker") or "TSLA").upper()
    occ, strike, ask = select_contract(ticker, "call")
    if not occ:
        return jsonify({"ok": False, "error": "no contract found"}), 200
    fill = float(ask or 1.00)
    target  = _tick(fill * (1 + DAY_TARGET_PCT))
    trigger = _tick(fill * (1 - _stop_pct()))
    payload = {
        "type": "OCO",
        "orders": [
            {"time-in-force": "Day", "order-type": "Limit", "price": str(target),
             "price-effect": "Credit",
             "legs": [{"instrument-type": "Equity Option", "symbol": occ,
                       "quantity": 1, "action": "Sell to Close"}]},
            {"time-in-force": "Day", "order-type": "Stop", "stop-trigger": str(trigger),
             "legs": [{"instrument-type": "Equity Option", "symbol": occ,
                       "quantity": 1, "action": "Sell to Close"}]},
        ],
    }
    try:
        r = requests.post(f"{TT_BASE}/accounts/{TT_ACCOUNT}/complex-orders/dry-run",
                          headers=_tt_headers(), json=payload, timeout=10)
        return jsonify({"ok": r.status_code in (200, 201), "http": r.status_code,
                        "contract": occ, "target": target, "stop": trigger,
                        "detail": (r.json() if r.headers.get("content-type", "").startswith("application/json") else r.text[:400])}), 200
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 200


@app.route("/status", methods=["GET"])
def status():
    s   = load_state()
    now = datetime.now(ET)
    pos = s.get("open_position")
    hb = _read_heartbeat()
    hb_age = round(time_module.time() - hb["ts"], 1) if hb and hb.get("ts") else None
    # v11.9 WATCHDOG: if this process claims the scheduler but the thread is
    # dead, revive it on the spot (any /status hit — e.g. an uptime monitor —
    # doubles as the resurrection trigger).
    global _scheduler_started
    _thread_alive = any(t.name == "tpp-scheduler" and t.is_alive() for t in threading.enumerate())
    if _sched_lock_fd is not None and not _thread_alive:
        log.critical(f"[{_BOOT_ID}] WATCHDOG: scheduler thread DEAD — reviving now")
        with _scheduler_lock:
            _scheduler_started = False
        _ensure_scheduler()
        try:
            send_emergency_dm(f"WATCHDOG revived a dead scheduler thread (boot {_BOOT_ID}). "
                              "Investigate logs, but trading continuity was preserved.")
        except Exception:
            pass
        _thread_alive = True
    return jsonify({
        "status":             "online",
        "version":            APP_VERSION,
        "boot_id":            _BOOT_ID,
        "boot_time_et":       _BOOT_TIME_ET,
        "serving_pid":        os.getpid(),
        "scheduler_in_this_process": _sched_lock_fd is not None,
        "scheduler_thread_alive":    _thread_alive,
        "heartbeat_boot_id":  hb.get("boot_id") if hb else None,
        "heartbeat_age_s":    hb_age,
        "risk_mode":          _risk().get("tier", "?"),
        "swing_active":       len(_swing_positions()),
        "swing_week_used":    _swing_week_count(),
        "swing_mode":         SWING_MODE,
        "swing_paper":        {"open": len(_paper_book()["open"]), **_paper_book()["stats"]},
        "swing_learned_filters": [t for _, _, t in _swing_learned_filters()],
        "journal":            {"total": len(_journal()),
                               "unsaved": sum(1 for _r in _journal() if not _r.get("_p")),
                               "by_kind": {k: sum(1 for _r in _journal() if _r.get("kind") == k)
                                           for k in ("day", "shadow", "swing_paper")}},
        "swing_live_ready":   {_s: swing_setup_proven(_s)[0] for _s in ("BREAKOUT", "BREAKDOWN", "PULLBACK")},
        "key_level_gate":     KEY_LEVEL_GATE,
        "day_trail":          " / ".join(f"+{t:.0%}->+{l:.0%}" for t, l in DAY_LADDER[:10]) + f" ... cap +{DAY_TARGET_PCT:.0%}",
        "quality_gates":      QUALITY_GATES,
        "drought_sessions":   _drought_sessions(),
        "drought_mode":       _drought_mode(),
        "day_engine":         DAY_ENGINE,
        "contract_mode":      DAY_CONTRACT_MODE,
        "day_target_pct":     DAY_TARGET_PCT,
        "window_end":         _win_end_label(),
        "day_max_losses":     DAY_MAX_LOSSES,
        "loss_limit_hit":     _day_loss_limit_hit(),
        "reversal_exception": REVERSAL_EXCEPTION,
        "reversal":           s.get("reversal"),
        "reversal_paper":     _revp_summary(),
        "shadow_scorecard":   _shadow_summary() if SHADOW_ON else None,
        "alloc_pct":          _risk()["alloc"],
        "stop_pct":           _stop_pct(),
        "no_trade_today":     _no_trade_today(),
        "quiet_bench_today":  _quiet_bench_today(),
        "time_et":            now.strftime("%Y-%m-%d %H:%M:%S ET"),
        "trade_count":        s["trade_count"],
        "circuit_breaker":    s["circuit_breaker"],
        "consecutive_losses": s["consecutive_losses"],
        "open_position":      pos is not None,
        "open_symbol":        pos["occ_symbol"] if pos else None,
        "last_reset_date":    s["last_reset_date"],
        "in_window":          _in_window(),
    }), 200


@app.route("/health", methods=["GET"])
def health():
    return status()


@app.route("/tt-test", methods=["GET"])
def tt_test():
    """Verify Tastytrade auth works without placing any order."""
    try:
        token = _tt_get_token()
        if token:
            return jsonify({"tastytrade_auth": "ok", "account": TT_ACCOUNT}), 200
        return jsonify({"tastytrade_auth": "failed", "reason": "no token returned"}), 500
    except Exception as e:
        return jsonify({"tastytrade_auth": "failed", "reason": str(e)}), 500


# ── / ─────────────────────────────────────────────────────────────────────────
@app.route("/wl-test", methods=["GET"])
def wl_test():
    """Dry-run: generate the watchlist with LIVE data right now. Nothing posts to Discord."""
    try:
        rows = []
        for _tk in TICKERS:
            lv  = get_key_levels(_tk)
            pmh = lv.get("pmh")
            pml = lv.get("pml")
            pc  = lv.get("prev_close")
            if pmh is None or pml is None:
                continue
            spot = _spot_price(_tk) or pc
            gap  = round(((spot - pc) / pc) * 100, 2) if (spot and pc) else None
            poc  = round((pmh + pml) / 2, 2)
            rows.append({"ticker": _tk, "price": spot, "gap": gap, "pmh": pmh, "pml": pml, "poc": poc})
        if not rows:
            return jsonify({"ok": False, "reason": "no level data"}), 500
        data_lines = [r["ticker"] + ": price=$" + str(r["price"]) + " gap=" + str(r["gap"]) + "% PMH=$" + str(r["pmh"]) + " PML=$" + str(r["pml"]) + " POC=$" + str(r["poc"]) for r in rows]
        _pr = (
            "You are Junior from The Portfolio Plug. Write the morning watchlist post for #daily-watchlist.\n"
            "RULES: NVDA and TSLA ONLY. Junior voice - direct, confident, educational, zero fluff, no disclaimers. "
            "For each ticker in its own block: bold ticker name, price, gap %, whether price sits near PMH (supply) or PML (demand), "
            "the POC level, and ONE clear sentence on what you are watching for (bounce, break, rejection). "
            "3-4 sentences per ticker max. End with exactly one line: Window opens 9:30 AM ET - alerts fire on confirmed setups only.\n"
            "DATA:\n" + "\n".join(data_lines)
        )
        _cl = anthropic_sdk.Anthropic(api_key=ANTHROPIC_API_KEY, timeout=60.0, max_retries=1)
        _rp = _cl.messages.create(model=CLAUDE_MODEL, max_tokens=600, messages=[{"role": "user", "content": _pr}])
        return jsonify({"ok": True, "rows": rows, "watchlist": _rp.content[0].text.strip()}), 200
    except Exception as e:
        return jsonify({"ok": False, "reason": str(e)}), 500


@app.route("/exec-test", methods=["GET"])
def exec_test():
    """Dry-run: dumps live chain diagnostics + runs select_contract. NO ORDER PLACED."""
    try:
        tk = str(request.args.get("ticker", "NVDA")).upper()
        dr = str(request.args.get("direction", "call")).lower()
        if tk not in TRADEABLE_TICKERS or dr not in ("call", "put"):
            return jsonify({"ok": False, "reason": "invalid params"}), 400
        spot   = _spot_price(tk)
        expiry = _next_friday()
        opt_type = "C" if dr == "call" else "P"
        resp = requests.get(
            f"{TT_BASE}/option-chains/{tk}/nested",
            headers=_tt_headers(),
            params={"expiration-date": expiry.strftime("%Y-%m-%d")},
            timeout=10,
        )
        chain_status = resp.status_code
        strikes = []
        if chain_status == 200:
            items0 = resp.json().get("data", {}).get("items", [])
            for it0 in items0:
                for ex0 in it0.get("expirations", []):
                    if ex0.get("expiration-date") == expiry.strftime("%Y-%m-%d"):
                        strikes = sorted(float(s["strike-price"]) for s in ex0.get("strikes", []) if s.get("strike-price"))
        sample = []
        if strikes and spot:
            atm = min(strikes, key=lambda s: abs(s - spot))
            ai  = strikes.index(atm)
            walk = strikes[ai:ai+6] if dr == "call" else list(reversed(strikes[max(0,ai-5):ai+1]))
            for st in walk:
                occ = (tk + "      ")[:6] + expiry.strftime("%y%m%d") + opt_type + ("%08d" % int(round(st * 1000)))
                q   = _live_option_quote(occ) or {}
                entry = {"strike": st, "occ": occ,
                         "bid": q.get("bid"), "ask": q.get("ask")}
                if not sample and q:
                    entry["raw"] = {k: q.get(k) for k in list(q.keys())[:20]}
                sample.append(entry)
        occ, strike, ask = select_contract(tk, dr)
        return jsonify({
            "ok": bool(occ), "ticker": tk, "direction": dr,
            "spot": spot, "expiry": expiry.strftime("%Y-%m-%d"),
            "chain_http": chain_status, "num_strikes": len(strikes),
            "sample_quotes": sample,
            "selected": ({"occ": occ, "strike": strike, "ask": ask,
                          "cost_per_contract": round(ask*100,2) if ask else None} if occ else None),
            "note": "DRY RUN - no order placed; zero bid/ask = market closed",
        }), 200
    except Exception as e:
        import traceback
        return jsonify({"ok": False, "reason": str(e), "trace": traceback.format_exc()[-400:]}), 500


@app.route("/quote-test", methods=["GET"])
def quote_test():
    """Probe 4 quote request variants to find the one Tastytrade answers. Read-only."""
    try:
        occ_padded = "NVDA  260717C00210000"
        compact = occ_padded.replace(" ", "")
        from urllib.parse import quote as _uq
        out = {}
        def probe(name, url, params=None):
            try:
                r = requests.get(url, headers=_tt_headers(), params=params, timeout=5)
                try:
                    d = r.json().get("data", {})
                    items = d.get("items", []) if isinstance(d, dict) else []
                    if not items and isinstance(d, dict) and d.get("symbol"):
                        items = [d]
                except Exception:
                    items = []
                first = items[0] if items else None
                out[name] = {"http": r.status_code, "n": len(items),
                             "keys": (sorted(list(first.keys()))[:14] if isinstance(first, dict) else None),
                             "bid": (first or {}).get("bid"), "ask": (first or {}).get("ask")}
            except Exception as e:
                out[name] = {"err": str(e)[:80]}
        probe("bytype_padded", f"{TT_BASE}/market-data/by-type?equity-option=" + _uq(occ_padded, safe=""))
        probe("bytype_compact", f"{TT_BASE}/market-data/by-type", {"equity-option": compact})
        probe("path_padded", f"{TT_BASE}/market-data/" + _uq(occ_padded, safe=""))
        probe("options_padded", f"{TT_BASE}/market-data/options", {"symbols[]": occ_padded})
        return jsonify(out), 200
    except Exception as e:
        return jsonify({"err": str(e)}), 500

@app.route("/order-test", methods=["GET"])
def order_test():
    """Validate the EXACT entry order payload against Tastytrade /orders/dry-run.
    NO ORDER IS PLACED - dry-run only. Proves symbology + buying power + payload."""
    try:
        tk = str(request.args.get("ticker", "NVDA")).upper()
        dr = str(request.args.get("direction", "call")).lower()
        if tk not in TRADEABLE_TICKERS or dr not in ("call", "put"):
            return jsonify({"ok": False, "reason": "invalid params"}), 400
        occ, strike, ask = select_contract(tk, dr)
        if not occ:
            return jsonify({"ok": False, "reason": "no contract selected"}), 200
        payload = {
            "time-in-force": "Day",
            "order-type":    "Market",
            "legs": [{"instrument-type": "Equity Option", "symbol": occ,
                      "quantity": 1, "action": "Buy to Open"}],
        }
        resp = requests.post(
            f"{TT_BASE}/accounts/{TT_ACCOUNT}/orders/dry-run",
            headers=_tt_headers(),
            json=payload,
            timeout=10,
        )
        body = {}
        try:
            body = resp.json()
        except Exception:
            body = {"raw": resp.text[:300]}
        d = body.get("data", {}) if isinstance(body, dict) else {}
        bp = d.get("buying-power-effect", {})
        return jsonify({
            "ok": resp.status_code in (200, 201),
            "http": resp.status_code,
            "contract": {"occ": occ, "strike": strike, "ask": ask},
            "order_status": (d.get("order", {}) or {}).get("status"),
            "buying_power_change": bp.get("change-in-buying-power"),
            "warnings": body.get("warnings") or d.get("warnings"),
            "errors": body.get("error") or body.get("errors"),
            "note": "DRY RUN via Tastytrade /orders/dry-run - nothing placed",
        }), 200
    except Exception as e:
        return jsonify({"ok": False, "reason": str(e)}), 500

@app.route("/structure-test", methods=["GET"])
def structure_test():
    """Live proof of session-structure tracking. Read-only, no orders."""
    try:
        tk = str(request.args.get("ticker", "NVDA")).upper()
        lv = get_key_levels(tk)
        c = get_latest_1min_candle(tk)
        if c:
            _update_structure(tk, c, lv.get("pmh"), lv.get("pml"))
        return jsonify({"candle": c, "structure": _mkt_structure.get(tk),
                        "context": _structure_context(tk, lv.get("pmh"), lv.get("pml"))}), 200
    except Exception as e:
        return jsonify({"err": str(e)}), 500

@app.route("/fill-test", methods=["GET"])
def fill_test():
    """Runs the live fill reader against REAL past order IDs from this account.
    Default IDs = the nine July 23 fills. Read-only; places nothing."""
    default_ids = ("486657096,486664254,486671221,486671958,486701499,"
                   "486710469,486726217,486731376,486770060")
    ids = [i.strip() for i in request.args.get("ids", default_ids).split(",") if i.strip()]
    rows, ok = [], 0
    for oid in ids[:20]:
        status, fill = _tt_order_status(oid)
        good = (status == "filled" and fill is not None)
        ok += 1 if good else 0
        rows.append({"order_id": oid, "status": status,
                     "fill_price": fill, "pass": good})
    return jsonify({"tested": len(rows), "passed": ok,
                    "verdict": "CERTIFIED" if ok == len(rows) else "FAILING",
                    "rows": rows}), 200


def _lab_bars(ticker: str, start_iso: str, end_iso: str, timeframe: str = "1Min") -> list:
    """Paginated Alpaca bars (SIP first: full volume) for the setup lab."""
    for feed in ("sip", "iex"):
        out, tok = [], None
        try:
            for _pg in range(12):
                params = {"timeframe": timeframe, "start": start_iso, "end": end_iso,
                          "limit": 10000, "sort": "asc", "feed": feed, "adjustment": "raw"}
                if tok:
                    params["page_token"] = tok
                r = requests.get(f"https://data.alpaca.markets/v2/stocks/{ticker}/bars",
                                 headers=_alpaca_headers(), params=params, timeout=15)
                if r.status_code != 200:
                    log.warning(f"lab bars {ticker} {feed} -> {r.status_code}")
                    out = []
                    break
                j = r.json()
                out += j.get("bars") or []
                tok = j.get("next_page_token")
                if not tok:
                    break
            if out:
                return out
        except Exception as e:
            log.warning(f"lab bars {ticker} {feed}: {e}")
    return []


def run_setup_lab(days: int = 30, tickers: list | None = None) -> dict:
    """v14.22 SETUP LAB: replay the last `days` sessions through setup_lab and
    score BREAKOUT / REVERSAL / CONTINUATION against the current live logic."""
    import setup_lab as SL
    tickers = tickers or list(TICKERS)
    end_d = datetime.now(ET).date()
    start_d = end_d - timedelta(days=int(days * 1.5) + 10)
    def _to_et_min(t):
        dt = datetime.fromisoformat(str(t).replace("Z", "+00:00")).astimezone(ET)
        return dt.hour * 60 + dt.minute
    def _et_day(t):
        return datetime.fromisoformat(str(t).replace("Z", "+00:00")).astimezone(ET).date().isoformat()
    rows, sessions = [], set()
    for tk in tickers:
        daily = _lab_bars(tk, start_d.isoformat() + "T00:00:00Z", end_d.isoformat() + "T00:00:00Z", "1Day")
        dmap = {_et_day(b["t"]) if "T" in str(b["t"]) else str(b["t"])[:10]: b for b in daily}
        dlist = sorted(dmap)
        mins = _lab_bars(tk, _et_utc(start_d.isoformat(), 4, 0), _et_utc(end_d.isoformat(), 0, 0))
        byday = {}
        for b in mins:
            byday.setdefault(_et_day(b["t"]), []).append(b)
        use = [d for d in sorted(byday) if d < end_d.isoformat()][-days:]
        for d in use:
            prior = [x for x in dlist if x < d]
            pd = dmap[prior[-1]] if prior else None
            day = SL.prepare_day(byday[d], _to_et_min, (pd["h"], pd["l"]) if pd else None)
            if len(day["rth"]) < 60:
                continue
            sessions.add(d)
            for tr in SL.run_day(day):
                tr.update({"ticker": tk, "date": d})
                tr.pop("end_i", None)
                rows.append(tr)
    rows.sort(key=lambda r: (r["date"], r["time"]))
    card = SL.scorecard(rows)
    text = SL.report_text(card, len(sessions), tickers)
    return {"sessions": len(sessions), "trades": rows, "card": card, "text": text}


@app.route("/setup-lab", methods=["GET"])
def setup_lab_route():
    """/setup-lab?days=30&send=1 - score the new setups on past sessions.
    Never places orders, never posts to member channels. send=1 DMs the
    scorecard + a CSV of every simulated trade."""
    _nw = datetime.now(ET)
    if _nw.weekday() < 5 and (9, 20) <= (_nw.hour, _nw.minute) <= (11, 35):
        return jsonify({"error": "lab disabled during live window (9:20-11:35 ET)"}), 409
    try:
        days = max(5, min(int(request.args.get("days", "30")), 60))
    except ValueError:
        days = 30
    try:
        res = run_setup_lab(days)
    except Exception as e:
        log.error(f"setup lab failed: {e}")
        return jsonify({"ok": False, "error": str(e)}), 200
    if request.args.get("send") == "1":
        try:
            _dm_send_chunks(res["text"], prefix="🧪 **TPP SETUP LAB**")
            import csv, io
            buf = io.StringIO()
            cols = ["date", "time", "ticker", "setup", "dir", "entry", "stop", "exit", "r", "usd",
                    "win", "reason", "mins", "risk_pct", "peak_r", "trough_r", "why"]
            w = csv.writer(buf); w.writerow(cols)
            for r in res["trades"]:
                w.writerow([r.get(c) for c in cols])
            _dm_upload(f"tpp_setup_lab_{days}d.csv", buf.getvalue().encode(),
                       f"📎 Every simulated trade ({len(res['trades'])}) — open in Excel/Google Sheets.")
        except Exception as e:
            log.warning(f"lab DM failed: {e}")
    if request.args.get("format") == "json":
        return jsonify({"ok": True, "sessions": res["sessions"], "card": res["card"],
                        "trades": res["trades"]}), 200
    return (res["text"] + "\n\n(DM sent)" if request.args.get("send") == "1" else res["text"]), 200, \
        {"Content-Type": "text/plain; charset=utf-8"}


@app.route("/replay-test", methods=["GET"])
def replay_test():
    """Replay any past session through the EXACT live decision path.
    /replay-test?ticker=TSLA&date=2026-07-20            -> structure/cross timeline only (free)
    /replay-test?ticker=TSLA&date=2026-07-20&claude=1   -> + a real Claude decision per bar (~66 calls)
    Never places orders. Never posts to Discord. Does not touch live session state."""
    ticker = str(request.args.get("ticker", "TSLA")).upper()
    day    = str(request.args.get("date", ""))
    use_claude = str(request.args.get("claude", "0")) == "1"
    # Chunking: Render's proxy caps requests near 100s, so a full-day Claude
    # replay (60+ sequential calls) can never return in one request. Evaluate
    # bars [claude_from, claude_to) per request (default 15-bar chunk).
    try:
        c_from = int(request.args.get("claude_from", "0"))
        c_to   = int(request.args.get("claude_to", str(c_from + 15)))
    except ValueError:
        return jsonify({"error": "claude_from/claude_to must be integers"}), 400
    if not day:
        return jsonify({"error": "date=YYYY-MM-DD required"}), 400
    # Never run replays inside the live scanning window: replay swaps live
    # session state and would race the scanner thread.
    _nw = datetime.now(ET)
    if _nw.strftime("%Y-%m-%d") != day and (9, 20) <= (_nw.hour, _nw.minute) <= (11, 35) and _nw.weekday() < 5:
        return jsonify({"error": "replay disabled during live window (9:20-11:35 ET)"}), 409

    # prior-day PMH/PML for that date
    p_start = (date.fromisoformat(day) - timedelta(days=7)).isoformat()
    pmh = pml = None
    for feed in ("iex", "sip", None):
        try:
            params = {"timeframe": "1Day", "limit": 10, "start": p_start, "end": day + "T00:00:00Z"}
            if feed:
                params["feed"] = feed
            r = requests.get(f"https://data.alpaca.markets/v2/stocks/{ticker}/bars",
                             headers=_alpaca_headers(), params=params, timeout=6)
            if r.status_code == 200 and r.json().get("bars"):
                b = r.json()["bars"][-1]
                pmh, pml = b["h"], b["l"]
                break
        except Exception:
            pass

    bars = _fetch_1min_bars(ticker, _et_utc(day, 9, 30), _et_utc(day, 11, 31), limit=200)
    if not bars:
        return jsonify({"error": "no bars for that date/ticker"}), 404

    saved = _mkt_structure.pop(ticker, None)   # protect live state
    timeline, approvals = [], []
    try:
        for _bi, b in enumerate(bars):
            c = {"open": b["o"], "high": b["h"], "low": b["l"],
                 "close": b["c"], "volume": b["v"], "t": b.get("t")}
            st = _update_structure(ticker, c, pmh, pml, day=day)
            row = {"t": b.get("t"), "open": b["o"], "high": b["h"], "low": b["l"],
                   "close": b["c"], "volume": b["v"], "vwap": c.get("vwap")}
            if use_claude and c_from <= _bi < c_to:
                alert = {"ticker": ticker, "alert_type": "REPLAY_1MIN",
                         "close": c["close"], "open": c["open"], "high": c["high"],
                         "low": c["low"], "volume": c["volume"], "pmh": pmh, "pml": pml}
                try:
                    _bt_et = (datetime.fromisoformat(str(b.get("t")).replace("Z", "+00:00"))
                              .astimezone(ET).strftime("%H:%M ET"))
                except Exception:
                    _bt_et = None
                d = call_claude(alert, {"trade_count": 0, "consecutive_losses": 0,
                                        "circuit_breaker": False, "open_position": None},
                                replay=True, as_of=_bt_et)
                if not d:
                    row["decision"] = "ERROR"
                    row["reason"] = "call_claude returned no decision (parse/API failure)"
                if d:
                    row["decision"] = d.get("decision")
                    row["reason"] = d.get("reason", "")[:160]
                    if d.get("decision") == "APPROVE":
                        approvals.append({"t": b.get("t"), "direction": d.get("direction"),
                                          "tier": d.get("tier"), "reason": d.get("reason", "")})
            timeline.append(row)
        final = _mkt_structure.get(ticker, {})
        result = {"ticker": ticker, "date": day, "pmh": pmh, "pml": pml,
                  "pm_high": final.get("pm_high"), "pm_low": final.get("pm_low"),
                  "or_low": final.get("or_low"), "or_high": final.get("or_high"),
                  "day_high": final.get("day_high"), "day_low": final.get("day_low"),
                  "crosses": final.get("crosses", {}), "bars": len(bars),
                  "claude_from": c_from if use_claude else None,
                  "claude_to": min(c_to, len(bars)) if use_claude else None,
                  "next_chunk": (day and use_claude and c_to < len(bars)) and (
                      "/replay-test?ticker=" + ticker + "&date=" + day
                      + "&claude=1&claude_from=" + str(c_to)
                      + "&claude_to=" + str(min(c_to + 15, len(bars)))) or None,
                  "approvals": approvals, "timeline": timeline}
    finally:
        if saved is not None:
            _mkt_structure[ticker] = saved
        else:
            _mkt_structure.pop(ticker, None)
    return jsonify(result), 200


@app.route("/", methods=["GET"])
def root():
    return jsonify({"status": "TPP Trading Server v5.0 — live"}), 200


# ══════════════════════════════════════════════════════════════════════════════
#  STARTUP
# ══════════════════════════════════════════════════════════════════════════════
_boot_done = False
_boot_guard = threading.Lock()


def _resync_day_state_from_discord():
    """A fresh instance starts with blank /tmp state. Before the scheduler
    runs, read today's OWN posts back from Discord so the day's facts survive
    a redeploy: (1) a wrap already posted today -> stamp last_wrap_date so we
    never post a second, contradictory wrap; (2) recap posts from today ->
    rebuild today_results so a later wrap reports the real tally. Best-effort:
    any failure leaves state blank, which is no worse than before."""
    import re as _re
    today_et = datetime.now(ET).date()

    def _msgs(channel):
        cid = CHANNEL_IDS.get(channel)
        if not cid:
            return []
        try:
            r = requests.get(f"{DISCORD_API}/channels/{cid}/messages",
                             headers={"Authorization": f"Bot {DISCORD_BOT_TOKEN}"},
                             params={"limit": 30}, timeout=10)
            return r.json() if r.status_code == 200 else []
        except Exception as e:
            log.warning(f"day-state resync: fetch {channel} failed: {e}")
            return []

    def _is_today(m):
        try:
            ts = datetime.fromisoformat(str(m.get("timestamp")).replace("Z", "+00:00"))
            return ts.astimezone(ET).date() == today_et
        except Exception:
            return False

    try:
        # (1) wrap dedup
        if any(_is_today(m) and "Window closed" in (m.get("content") or "")
               for m in _msgs("daily-watchlist")):
            with _state_lock:
                s = load_state()
                s["last_wrap_date"] = today_et.isoformat()
                _commit(s)
            log.info("day-state resync: wrap already posted today — stamped")

        # (2) rebuild today's results from our own recap posts
        results = []
        pat = _re.compile(
            r"(✅|❌) \*\*(\S+) .*?CLOSED\*\*.*?P&L: ([+-][\d.]+)% \(([+-]?)\$([\d.]+) total",
            _re.S)
        for m in reversed(_msgs("day-trade-signals")):   # recaps live here (v13.9 flip)
            if not _is_today(m):
                continue
            g = pat.search(m.get("content") or "")
            if g:
                _sign = -1.0 if (g.group(1) == "❌" or g.group(4) == "-") else 1.0
                results.append({"ticker": g.group(2), "win": g.group(1) == "✅",
                                "pnl_pct": float(g.group(3)) / 100.0,
                                "pnl_dollar": _sign * abs(float(g.group(5)))})
        if results:
            with _state_lock:
                s = load_state()
                if not s.get("today_results"):
                    s["today_results"] = results
                    _commit(s)
            log.info(f"day-state resync: rebuilt {len(results)} trade result(s) from recaps")
        # v14.5: swing week counter rebuilt from the swing channel (🟢 SWING
        # entry posts this ISO week) so a restart can't reopen used slots
        try:
            _wk = _iso_week_key()
            _cnt = 0
            for m in _msgs("swing-trade-signals"):
                if "🟢 **SWING" not in (m.get("content") or ""):
                    continue
                try:
                    ts = datetime.fromisoformat(str(m.get("timestamp")).replace("Z", "+00:00"))
                    y, w, _d = ts.astimezone(ET).date().isocalendar()
                    if f"{y}-W{w:02d}" == _wk:
                        _cnt += 1
                except Exception:
                    continue
            if _cnt:
                with _state_lock:
                    s = load_state()
                    wk = s.get("swing_week") or {}
                    if int(wk.get(_wk) or 0) < _cnt:
                        wk = {_wk: _cnt}
                        s["swing_week"] = wk
                        _commit(s)
                        log.info(f"day-state resync: swing week count restored to {_cnt}")
        except Exception as _swe:
            log.warning(f"swing week resync failed (non-fatal): {_swe}")

        # v13.7: the day's entry count = trades closed today + a position open now
        with _state_lock:
            s = load_state()
            _implied = len(s.get("today_results") or []) + (1 if s.get("open_position") else 0)
            if int(s.get("trade_count") or 0) < _implied:
                s["trade_count"] = _implied
                _commit(s)
                log.info(f"day-state resync: trade_count restored to {_implied}")
    except Exception as e:
        log.warning(f"day-state resync failed (non-fatal): {e}")


def _boot_in_worker():
    """v11.2: ALL boot work happens here, in the process that serves HTTP —
    never at module import. This makes the app immune to gunicorn preload /
    fork topology: master imports nothing but definitions; the worker that
    answers requests is the same process that runs the scheduler, owns the
    structure, and holds the state. Called from gunicorn.conf.py
    post_worker_init, from Flask's first request as a fallback, and from
    __main__ for direct runs."""
    global _boot_done, _BOOT_ID
    with _boot_guard:
        if _boot_done:
            return
        _boot_done = True
    if os.getpid() != _IMPORT_PID:
        # We are a forked child of a preloading master — mint our own identity
        _BOOT_ID = _uuid.uuid4().hex[:6]
    log.info(f"[{_BOOT_ID}] worker boot (pid {os.getpid()}, import pid {_IMPORT_PID}) — "
             "state/structure/adoption/scheduler starting IN THIS PROCESS")
    load_state()
    _hydrate_structure()
    _adopt_broker_positions()
    _resync_day_state_from_discord()
    _paper_resync_from_dm()
    _revp_resync_from_dm()
    try:
        _journal_resync()
    except Exception as _jre:
        log.warning(f"journal resync failed: {_jre}")
    _ensure_scheduler()


@app.before_request
def _boot_fallback():
    if not _boot_done:
        _boot_in_worker()


if __name__ == "__main__":
    _boot_in_worker()
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port, debug=False)
