"""
All tunables for the backtest pipeline in ONE place. Every value can be overridden by an
environment variable of the same name (prefix BT_) where it makes sense.
Nothing in here is imported by the live trading path.
"""
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

def _f(name, default):  return float(os.environ.get("BT_" + name, default))
def _i(name, default):  return int(float(os.environ.get("BT_" + name, default)))
def _s(name, default):  return os.environ.get("BT_" + name, default)
def _b(name, default):  return os.environ.get("BT_" + name, "true" if default else "false").lower() in ("1", "true", "yes", "on")

# ── paths ────────────────────────────────────────────────────────────────────
CACHE_DIR = Path(_s("CACHE_DIR", str(ROOT / "data" / "mt5_cache")))
RUNS_DIR  = Path(_s("RUNS_DIR",  str(ROOT / "State" / "backtests")))
DB_PATH   = Path(_s("DB_PATH",   str(ROOT / "Database" / "backtest_runs.db")))
CANDIDATES_FILE = ROOT / "State" / "strategy_candidates.json"

# ── data ─────────────────────────────────────────────────────────────────────
BAR_MINUTES        = 15          # the harness/adapters are built around 15m bars
BAR_MINUTES_MAP    = {"1m": 1, "5m": 5, "15m": 15, "30m": 30, "1h": 60, "4h": 240, "1d": 1440, "1w": 10080}
DEFAULT_DAYS       = 180
MIN_DAYS, MAX_DAYS = _i("MIN_DAYS", 30), _i("MAX_DAYS", 3650)
MIN_COVERAGE       = _f("MIN_COVERAGE", 0.90)   # share of expected trading days that must have data
D1_ROLLOVER_MODE   = _s("D1_ROLLOVER_MODE", "utc")   # "utc" (default/legacy) or "broker" (ServerClock daily open)
TICK_CHUNK_HOURS   = 6
DOWNLOAD_RETRIES   = 3
# MT5 returns timestamps in BROKER SERVER TIME (labelled as if UTC). We convert with a rule:
#   winter offset hours + DST rule ("us" = switches with US DST like most FX brokers incl. XM,
#   "eu" = EET/EEST, "none" = server is UTC).  VERIFY with:  python -m backtesting.pipeline.mt5_downloader --probe
SERVER_UTC_OFFSET_WINTER = _f("MT5_SERVER_UTC_OFFSET", 2)
SERVER_DST_RULE          = _s("MT5_SERVER_DST_RULE", "us")
SYMBOL_OVERRIDES_JSON    = os.environ.get("BT_SYMBOL_OVERRIDES", "")   # {"XAUUSD=X": "GOLD#"}

# ── execution realism ────────────────────────────────────────────────────────
RISK_PER_TRADE     = _f("RISK_PER_TRADE", 0.01)   # additive (non-compounding) sizing for reporting
MAX_OPEN_TRADES    = _i("MAX_OPEN_TRADES", 1)    # per symbol. Legacy harness allowed 23 concurrent.
LOOKAHEAD_BARS     = 200
SLIPPAGE_SPREAD_FRAC = _f("SLIPPAGE_SPREAD_FRAC", 0.25)  # slippage = fraction of the real spread
COMMISSION_PER_LOT_RT = _f("COMMISSION_PER_LOT_RT", 0.0) # account currency per 1.0 lot round turn
MAX_COST_R         = _f("MAX_COST_R", 0.35)      # skip trades whose friction exceeds this share of 1R
ENFORCE_KILL_ZONES = False
USE_MTF_GATE       = True
USE_BIAS_GATE      = True
ALLOW_SESSION_GAPS = _b("ALLOW_SESSION_GAPS", True)    # allow normal FX/metals weekend closures
SCALE_WINDOWS_BY_TF = _b("SCALE_WINDOWS_BY_TF", True)
ASK_SHORT_TRIGGERS = _b("ASK_SHORT_TRIGGERS", True)    # shift short stop/TP triggers by spread on BID bars
USE_EXIT_SPREAD    = _b("USE_EXIT_SPREAD", True)       # evaluate spread at exit bar + asymmetric entry/exit spread
SWAP_LONG_R_DAY    = _f("SWAP_LONG_R_DAY", 0.0)        # overnight swap cost in R per calendar day (long)
SWAP_SHORT_R_DAY   = _f("SWAP_SHORT_R_DAY", 0.0)       # overnight swap cost in R per calendar day (short)
TRIPLE_WED_SWAP    = _b("TRIPLE_WED_SWAP", True)       # 3x rollover swap on Wednesday night FX rollovers
DEFAULT_FRICTION_PROFILE = _s("FRICTION_PROFILE", "ecn")  # "zero" | "ecn" | "conservative"

FRICTION_PROFILES = {
    "zero": {
        "forex":   {"commission_per_lot": 0.0, "slippage_frac": 0.25, "swap_long_r_day": 0.0,    "swap_short_r_day": 0.0},
        "metals":  {"commission_per_lot": 0.0, "slippage_frac": 0.25, "swap_long_r_day": 0.0,    "swap_short_r_day": 0.0},
        "crypto":  {"commission_per_lot": 0.0, "slippage_frac": 0.25, "swap_long_r_day": 0.0,    "swap_short_r_day": 0.0},
        "default": {"commission_per_lot": 0.0, "slippage_frac": 0.25, "swap_long_r_day": 0.0,    "swap_short_r_day": 0.0},
    },
    "ecn": {
        "forex":   {"commission_per_lot": 7.0, "slippage_frac": 0.25, "swap_long_r_day": -0.008, "swap_short_r_day": -0.004},
        "metals":  {"commission_per_lot": 7.0, "slippage_frac": 0.30, "swap_long_r_day": -0.015, "swap_short_r_day": 0.002},
        "crypto":  {"commission_per_lot": 0.0, "slippage_frac": 0.40, "swap_long_r_day": -0.030, "swap_short_r_day": -0.030},
        "default": {"commission_per_lot": 4.0, "slippage_frac": 0.25, "swap_long_r_day": -0.010, "swap_short_r_day": -0.010},
    },
    "conservative": {
        "forex":   {"commission_per_lot": 10.0, "slippage_frac": 0.50, "swap_long_r_day": -0.012, "swap_short_r_day": -0.008},
        "metals":  {"commission_per_lot": 10.0, "slippage_frac": 0.50, "swap_long_r_day": -0.020, "swap_short_r_day": -0.005},
        "crypto":  {"commission_per_lot": 0.0,  "slippage_frac": 0.60, "swap_long_r_day": -0.045, "swap_short_r_day": -0.045},
        "default": {"commission_per_lot": 6.0,  "slippage_frac": 0.50, "swap_long_r_day": -0.015, "swap_short_r_day": -0.015},
    },
}

def get_friction_profile(symbol: str, profile: str = None) -> dict:
    """Return asset-class-aware commission/slippage/swap defaults for a named friction profile."""
    prof_name = (profile or DEFAULT_FRICTION_PROFILE or "zero").strip().lower()
    prof = FRICTION_PROFILES.get(prof_name, FRICTION_PROFILES["zero"])
    s = str(symbol or "").upper()
    if any(k in s for k in ("BTC", "ETH", "SOL", "XRP", "DOGE", "USDT", "-USD")):
        cls = "crypto"
    elif any(k in s for k in ("XAU", "XAG", "GOLD", "SILVER", "GC=F", "SI=F")):
        cls = "metals"
    elif "=X" in s or (len(s.replace("/", "")) == 6 and any(c in s for c in ("EUR", "GBP", "JPY", "AUD", "CHF", "CAD", "NZD"))):
        cls = "forex"
    else:
        cls = "default"
    return {"profile": prof_name, "asset_class": cls, **prof[cls]}

def scale_bars_from_15m(bars_15m: int, bar_minutes: int = None, min_bars: int = 1) -> int:
    """Scale a 15m bar window proportionally to target timeframe while keeping 15m exact."""
    bm = int(bar_minutes or BAR_MINUTES)
    if bm == 15:
        return max(min_bars, int(bars_15m))
    return max(min_bars, int(round(float(bars_15m) * 15.0 / max(1, bm))))

def lookahead_bars_for_tf(bar_minutes: int = None) -> int:
    """Scale max holding timeout horizon for bar timeframe (exact 200 on 15m)."""
    bm = int(bar_minutes or BAR_MINUTES)
    if bm <= 15:
        return scale_bars_from_15m(LOOKAHEAD_BARS, bm, min_bars=LOOKAHEAD_BARS)
    return scale_bars_from_15m(LOOKAHEAD_BARS, bm, min_bars=20)

def wfo_window_days_for_tf(bar_minutes: int = None) -> tuple[int, int]:
    """Return (is_days, oos_days) scaled by bar timeframe without lowering MIN_*_TRADES."""
    bm = int(bar_minutes or BAR_MINUTES)
    is_d, oos_d = int(WFO["IS_DAYS"]), int(WFO["OOS_DAYS"])
    if not SCALE_WINDOWS_BY_TF or bm < 60:
        return is_d, oos_d
    if bm >= 10080:
        return max(is_d, 520), max(oos_d, 130)
    if bm >= 1440:
        return max(is_d, 240), max(oos_d, 60)
    if bm >= 240:
        return max(is_d, 120), max(oos_d, 40)
    return max(is_d, 90), max(oos_d, 30)

# ── gates ────────────────────────────────────────────────────────────────────
MIN_TRADES = _i("MIN_TRADES", 30)
MC = dict(N=5000, P_NEG_MAX=0.10, DD95_MAX_PCT=25.0, RUIN_DD_PCT=30.0, P_RUIN_MAX=0.05,
          COST_MULT=2.0, DROP_FRAC=0.15, SEED=12345)
WFO = dict(IS_DAYS=60, OOS_DAYS=20, MIN_WINDOWS=3, MAX_TRIALS=30, MIN_IS_TRADES=20,
           MIN_OOS_TRADES=20, WFE_MIN=0.5, POS_WINDOWS_MIN=0.6, SEED=777,
           CLIP_IS_EXITS=_b("WFO_CLIP_IS_EXITS", True),
           PURGE_BARS=_i("WFO_PURGE_BARS", 5),
           EMBARGO_BARS=_i("WFO_EMBARGO_BARS", 5))
HOLDOUT_ISOLATE   = _b("HOLDOUT_ISOLATE", True)     # isolate Phases 2-4 to IS bars + gate verdict on holdout
HOLDOUT_MAX_EVALS = _i("HOLDOUT_MAX_EVALS", 1)        # single-use holdout enforcement per (lineage, holdout_hash)
HOLDOUT_ALPHA     = _f("HOLDOUT_ALPHA", 0.10)         # one-sided Bonferroni alpha for holdout t-stat bar
HOLDOUT_MIN_TRADES = _i("HOLDOUT_MIN_TRADES", 30)     # minimum trades required for a decisive holdout verdict
ENABLE_DSR_PBO_GATES = _b("ENABLE_DSR_PBO_GATES", True)   # compute and gate verdict on DSR + PBO
DSR_MIN           = _f("DSR_MIN", 0.95)
PBO_MAX           = _f("PBO_MAX", 0.50)
SENS = dict(STEPS=(-2, -1, 1, 2), SPIKE_RET=0.30, PLATEAU_RET=0.50, JOINT_DRAWS=40,
            JOINT_POS_MIN=0.70, PLATEAU_FRAC_MIN=0.70, REGIME_MIN_TRADES=15,
            REGIME_BLOWUP=-0.25, REGIME_PASS_FRAC=0.50, SEED=4242)

# ── notifications / council ──────────────────────────────────────────────────
COUNCIL_URL       = os.environ.get("COUNCIL_URL", f"http://127.0.0.1:{os.environ.get('COUNCIL_PORT', '8766')}")
COUNCIL_SECRET    = os.environ.get("COUNCIL_API_SECRET", "")
COUNCIL_ON_PHASE_FAILURE = _s("COUNCIL_ON_PHASE_FAILURE", "false").lower() == "true"
COUNCIL_MAX_LINEAGE_ITER = _i("COUNCIL_MAX_LINEAGE_ITER", 3)
COUNCIL_CREATE_CHILD     = _s("COUNCIL_CREATE_CHILD", "true").lower() == "true"
HISTORY_LIMIT = 15
