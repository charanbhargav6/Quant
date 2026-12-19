"""
Persistent Prop Firm Evaluation Profiles & Rules Registry
=========================================================
Provides realistic built-in presets for major prop firms (FTMO, FundedNext,
The5ers, FundingPips, E8 Markets, TopStep, Apex) plus user-created custom
evaluation profiles stored in State/prop_firm_profiles.json.
"""
from __future__ import annotations

import copy
import json
import re
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional

_ROOT = Path(__file__).resolve().parent.parent
_CUSTOM_FILE = _ROOT / "State" / "prop_firm_profiles.json"
_LOCK = threading.RLock()

VALID_DD_TYPES = {"static_initial", "eod_trailing", "intraday_trailing"}
VALID_DAILY_BASIS = {"max_balance_equity", "balance", "equity", "none"}

BUILTIN_PROFILES: List[Dict[str, Any]] = [
    {
        "id": "ftmo_2step_normal",
        "name": "FTMO 2-Step Standard",
        "firm": "FTMO",
        "category": "cfd_fx",
        "builtin": True,
        "account_size": 100000.0,
        "leverage": 100,
        "phases": [
            {"name": "Phase 1 (Challenge)", "target_pct": 10.0, "min_days": 4, "max_days": None},
            {"name": "Phase 2 (Verification)", "target_pct": 5.0, "min_days": 4, "max_days": None},
        ],
        "funded_payout_target_pct": 5.0,
        "daily_dd_pct": 5.0,
        "daily_dd_basis": "max_balance_equity",
        "max_dd_pct": 10.0,
        "drawdown_type": "static_initial",
        "trailing_locks_at_initial": False,
        "max_positions": None,
        "max_risk_per_trade_pct": None,
        "hedging_allowed": True,
        "weekend_holding": False,
        "overnight_holding": True,
        "stop_loss_required": False,
        "news_trade_window_min": 2,
        "consistency_max_day_pct": None,
        "challenge_fee_usd": 590.0,
        "profit_split_pct": 80.0,
        "notes": "Static 10% max loss, 5% daily loss, ±2 min high-impact news blackout, no weekend holding.",
    },
    {
        "id": "ftmo_2step_swing",
        "name": "FTMO 2-Step Swing",
        "firm": "FTMO",
        "category": "cfd_fx",
        "builtin": True,
        "account_size": 100000.0,
        "leverage": 30,
        "phases": [
            {"name": "Phase 1 (Challenge)", "target_pct": 10.0, "min_days": 4, "max_days": None},
            {"name": "Phase 2 (Verification)", "target_pct": 5.0, "min_days": 4, "max_days": None},
        ],
        "funded_payout_target_pct": 5.0,
        "daily_dd_pct": 5.0,
        "daily_dd_basis": "max_balance_equity",
        "max_dd_pct": 10.0,
        "drawdown_type": "static_initial",
        "trailing_locks_at_initial": False,
        "max_positions": None,
        "max_risk_per_trade_pct": None,
        "hedging_allowed": True,
        "weekend_holding": True,
        "overnight_holding": True,
        "stop_loss_required": False,
        "news_trade_window_min": 0,
        "consistency_max_day_pct": None,
        "challenge_fee_usd": 590.0,
        "profit_split_pct": 80.0,
        "notes": "News trading & weekend holding allowed; 1:30 leverage.",
    },
    {
        "id": "ftmo_1step",
        "name": "FTMO / Standard 1-Step",
        "firm": "FTMO",
        "category": "cfd_fx",
        "builtin": True,
        "account_size": 100000.0,
        "leverage": 30,
        "phases": [
            {"name": "Phase 1 (1-Step)", "target_pct": 10.0, "min_days": 4, "max_days": None},
        ],
        "funded_payout_target_pct": 5.0,
        "daily_dd_pct": 3.0,
        "daily_dd_basis": "max_balance_equity",
        "max_dd_pct": 6.0,
        "drawdown_type": "eod_trailing",
        "trailing_locks_at_initial": True,
        "max_positions": None,
        "max_risk_per_trade_pct": None,
        "hedging_allowed": True,
        "weekend_holding": False,
        "overnight_holding": True,
        "stop_loss_required": False,
        "news_trade_window_min": 2,
        "consistency_max_day_pct": None,
        "challenge_fee_usd": 620.0,
        "profit_split_pct": 80.0,
        "notes": "Single 10% target with tighter 3% daily and 6% EOD trailing DD.",
    },
    {
        "id": "fundednext_stellar_2step",
        "name": "FundedNext Stellar 2-Step",
        "firm": "FundedNext",
        "category": "cfd_fx",
        "builtin": True,
        "account_size": 100000.0,
        "leverage": 100,
        "phases": [
            {"name": "Phase 1", "target_pct": 8.0, "min_days": 5, "max_days": None},
            {"name": "Phase 2", "target_pct": 5.0, "min_days": 5, "max_days": None},
        ],
        "funded_payout_target_pct": 5.0,
        "daily_dd_pct": 5.0,
        "daily_dd_basis": "max_balance_equity",
        "max_dd_pct": 10.0,
        "drawdown_type": "static_initial",
        "trailing_locks_at_initial": False,
        "max_positions": None,
        "max_risk_per_trade_pct": None,
        "hedging_allowed": True,
        "weekend_holding": True,
        "overnight_holding": True,
        "stop_loss_required": False,
        "news_trade_window_min": 0,
        "consistency_max_day_pct": None,
        "challenge_fee_usd": 519.0,
        "profit_split_pct": 85.0,
        "notes": "8% / 5% targets, 10% static DD, 5 min days, news & weekend allowed.",
    },
    {
        "id": "fundednext_stellar_1step",
        "name": "FundedNext Stellar 1-Step",
        "firm": "FundedNext",
        "category": "cfd_fx",
        "builtin": True,
        "account_size": 100000.0,
        "leverage": 30,
        "phases": [
            {"name": "Phase 1 (1-Step)", "target_pct": 10.0, "min_days": 2, "max_days": None},
        ],
        "funded_payout_target_pct": 5.0,
        "daily_dd_pct": 3.0,
        "daily_dd_basis": "max_balance_equity",
        "max_dd_pct": 6.0,
        "drawdown_type": "static_initial",
        "trailing_locks_at_initial": False,
        "max_positions": None,
        "max_risk_per_trade_pct": None,
        "hedging_allowed": True,
        "weekend_holding": True,
        "overnight_holding": True,
        "stop_loss_required": False,
        "news_trade_window_min": 0,
        "consistency_max_day_pct": None,
        "challenge_fee_usd": 549.0,
        "profit_split_pct": 90.0,
        "notes": "Single-step 10% target, 3% daily, 6% static DD, 2 min trading days.",
    },
    {
        "id": "the5ers_high_stakes",
        "name": "The5ers High Stakes 2-Step",
        "firm": "The5ers",
        "category": "cfd_fx",
        "builtin": True,
        "account_size": 100000.0,
        "leverage": 100,
        "phases": [
            {"name": "Step 1", "target_pct": 8.0, "min_days": 3, "max_days": None},
            {"name": "Step 2", "target_pct": 5.0, "min_days": 3, "max_days": None},
        ],
        "funded_payout_target_pct": 5.0,
        "daily_dd_pct": 5.0,
        "daily_dd_basis": "max_balance_equity",
        "max_dd_pct": 10.0,
        "drawdown_type": "static_initial",
        "trailing_locks_at_initial": False,
        "max_positions": None,
        "max_risk_per_trade_pct": None,
        "hedging_allowed": True,
        "weekend_holding": True,
        "overnight_holding": True,
        "stop_loss_required": False,
        "news_trade_window_min": 2,
        "consistency_max_day_pct": None,
        "challenge_fee_usd": 495.0,
        "profit_split_pct": 80.0,
        "notes": "8% -> 5% targets, 5% daily / 10% static DD, ±2m news window restriction.",
    },
    {
        "id": "the5ers_bootcamp",
        "name": "The5ers Bootcamp 3-Step",
        "firm": "The5ers",
        "category": "cfd_fx",
        "builtin": True,
        "account_size": 100000.0,
        "leverage": 10,
        "phases": [
            {"name": "Step 1", "target_pct": 6.0, "min_days": 0, "max_days": None},
            {"name": "Step 2", "target_pct": 6.0, "min_days": 0, "max_days": None},
            {"name": "Step 3", "target_pct": 6.0, "min_days": 0, "max_days": None},
        ],
        "funded_payout_target_pct": 5.0,
        "daily_dd_pct": None,
        "daily_dd_basis": "none",
        "max_dd_pct": 5.0,
        "drawdown_type": "static_initial",
        "trailing_locks_at_initial": False,
        "max_positions": None,
        "max_risk_per_trade_pct": 2.0,
        "hedging_allowed": True,
        "weekend_holding": True,
        "overnight_holding": True,
        "stop_loss_required": True,
        "news_trade_window_min": 0,
        "consistency_max_day_pct": None,
        "challenge_fee_usd": 95.0,
        "profit_split_pct": 80.0,
        "notes": "3 phases × 6% target, 5% max static DD per step, SL mandatory.",
    },
    {
        "id": "fundingpips_2step",
        "name": "FundingPips 2-Step Standard",
        "firm": "FundingPips",
        "category": "cfd_fx",
        "builtin": True,
        "account_size": 100000.0,
        "leverage": 100,
        "phases": [
            {"name": "Evaluation", "target_pct": 8.0, "min_days": 3, "max_days": None},
            {"name": "Master Eval", "target_pct": 5.0, "min_days": 3, "max_days": None},
        ],
        "funded_payout_target_pct": 5.0,
        "daily_dd_pct": 5.0,
        "daily_dd_basis": "max_balance_equity",
        "max_dd_pct": 10.0,
        "drawdown_type": "static_initial",
        "trailing_locks_at_initial": False,
        "max_positions": None,
        "max_risk_per_trade_pct": None,
        "hedging_allowed": True,
        "weekend_holding": True,
        "overnight_holding": True,
        "stop_loss_required": False,
        "news_trade_window_min": 5,
        "consistency_max_day_pct": None,
        "challenge_fee_usd": 399.0,
        "profit_split_pct": 80.0,
        "notes": "8% / 5% targets, 5% daily / 10% static DD, ±5m news blackout window.",
    },
    {
        "id": "fundingpips_2step_pro",
        "name": "FundingPips 2-Step Pro",
        "firm": "FundingPips",
        "category": "cfd_fx",
        "builtin": True,
        "account_size": 100000.0,
        "leverage": 100,
        "phases": [
            {"name": "Phase 1 (Pro)", "target_pct": 6.0, "min_days": 0, "max_days": None},
            {"name": "Phase 2 (Pro)", "target_pct": 6.0, "min_days": 0, "max_days": None},
        ],
        "funded_payout_target_pct": 5.0,
        "daily_dd_pct": 3.0,
        "daily_dd_basis": "max_balance_equity",
        "max_dd_pct": 6.0,
        "drawdown_type": "static_initial",
        "trailing_locks_at_initial": False,
        "max_positions": None,
        "max_risk_per_trade_pct": None,
        "hedging_allowed": True,
        "weekend_holding": True,
        "overnight_holding": True,
        "stop_loss_required": False,
        "news_trade_window_min": 5,
        "consistency_max_day_pct": None,
        "challenge_fee_usd": 359.0,
        "profit_split_pct": 80.0,
        "notes": "6% / 6% targets, 3% daily / 6% static DD, 0 min days, ±5m Master funded news window.",
    },
    {
        "id": "legion_2step",
        "name": "Legion Funding 2-Step",
        "firm": "Legion Funding",
        "category": "cfd_fx",
        "builtin": True,
        "account_size": 100000.0,
        "leverage": 100,
        "phases": [
            {"name": "Phase 1", "target_pct": 8.0, "min_days": 3, "max_days": None},
            {"name": "Phase 2", "target_pct": 5.0, "min_days": 3, "max_days": None},
        ],
        "funded_payout_target_pct": 5.0,
        "daily_dd_pct": 4.0,
        "daily_dd_basis": "max_balance_equity",
        "max_dd_pct": 10.0,
        "drawdown_type": "static_initial",
        "trailing_locks_at_initial": False,
        "max_positions": None,
        "max_risk_per_trade_pct": None,
        "hedging_allowed": True,
        "weekend_holding": False,
        "overnight_holding": True,
        "stop_loss_required": False,
        "news_trade_window_min": 0,
        "consistency_max_day_pct": None,
        "challenge_fee_usd": 449.0,
        "profit_split_pct": 80.0,
        "notes": "8% / 5% targets, 4% daily / 10% static DD, 3 min days, news allowed, auto-close before weekend.",
    },
    {
        "id": "legion_1step",
        "name": "Legion Funding 1-Step",
        "firm": "Legion Funding",
        "category": "cfd_fx",
        "builtin": True,
        "account_size": 100000.0,
        "leverage": 50,
        "phases": [
            {"name": "Phase 1 (1-Step)", "target_pct": 10.0, "min_days": 4, "max_days": None},
        ],
        "funded_payout_target_pct": 5.0,
        "daily_dd_pct": 3.0,
        "daily_dd_basis": "max_balance_equity",
        "max_dd_pct": 6.0,
        "drawdown_type": "eod_trailing",
        "trailing_locks_at_initial": True,
        "max_positions": None,
        "max_risk_per_trade_pct": None,
        "hedging_allowed": True,
        "weekend_holding": False,
        "overnight_holding": True,
        "stop_loss_required": False,
        "news_trade_window_min": 0,
        "consistency_max_day_pct": None,
        "challenge_fee_usd": 499.0,
        "profit_split_pct": 80.0,
        "notes": "10% single target, 3% daily / 6% EOD trailing DD (locks at initial), 4 min days, no weekend hold.",
    },
    {
        "id": "e8_one",
        "name": "E8 Markets E8 One (1-Step)",
        "firm": "E8 Markets",
        "category": "cfd_fx",
        "builtin": True,
        "account_size": 100000.0,
        "leverage": 50,
        "phases": [
            {"name": "E8 One Eval", "target_pct": 9.0, "min_days": 0, "max_days": None},
        ],
        "funded_payout_target_pct": 5.0,
        "daily_dd_pct": 4.0,
        "daily_dd_basis": "max_balance_equity",
        "max_dd_pct": 6.0,
        "drawdown_type": "eod_trailing",
        "trailing_locks_at_initial": True,
        "max_positions": None,
        "max_risk_per_trade_pct": None,
        "hedging_allowed": True,
        "weekend_holding": True,
        "overnight_holding": True,
        "stop_loss_required": False,
        "news_trade_window_min": 0,
        "consistency_max_day_pct": 40.0,
        "challenge_fee_usd": 528.0,
        "profit_split_pct": 80.0,
        "notes": "1-Step 9% target, 6% EOD trailing DD (locks at initial), 40% best-day consistency.",
    },
    {
        "id": "topstep_50k",
        "name": "TopStep 50K Combine",
        "firm": "TopStep",
        "category": "futures",
        "builtin": True,
        "account_size": 50000.0,
        "leverage": 50,
        "phases": [
            {"name": "Trading Combine", "target_pct": 6.0, "min_days": 2, "max_days": None},
        ],
        "funded_payout_target_pct": 4.0,
        "daily_dd_pct": 2.0,
        "daily_dd_basis": "balance",
        "max_dd_pct": 4.0,
        "drawdown_type": "eod_trailing",
        "trailing_locks_at_initial": True,
        "max_positions": 5,
        "max_risk_per_trade_pct": None,
        "hedging_allowed": False,
        "weekend_holding": False,
        "overnight_holding": False,
        "stop_loss_required": False,
        "news_trade_window_min": 0,
        "consistency_max_day_pct": 50.0,
        "challenge_fee_usd": 49.0,
        "profit_split_pct": 90.0,
        "notes": "6% target ($3k on $50k), 4% EOD trailing DD, 50% consistency, max 5 pos, no hedging/overnight.",
    },
    {
        "id": "apex_50k_trailing",
        "name": "Apex 50K (Intraday Trailing)",
        "firm": "Apex Trader",
        "category": "futures",
        "builtin": True,
        "account_size": 50000.0,
        "leverage": 50,
        "phases": [
            {"name": "Evaluation", "target_pct": 6.0, "min_days": 7, "max_days": None},
        ],
        "funded_payout_target_pct": 4.0,
        "daily_dd_pct": None,
        "daily_dd_basis": "none",
        "max_dd_pct": 5.0,
        "drawdown_type": "intraday_trailing",
        "trailing_locks_at_initial": True,
        "max_positions": 10,
        "max_risk_per_trade_pct": None,
        "hedging_allowed": False,
        "weekend_holding": False,
        "overnight_holding": False,
        "stop_loss_required": False,
        "news_trade_window_min": 0,
        "consistency_max_day_pct": 30.0,
        "challenge_fee_usd": 167.0,
        "profit_split_pct": 90.0,
        "notes": "5% intraday open-equity trailing DD locking at initial balance, 7 min days, 30% consistency, no hedging.",
    },
]


def _slug(text: str) -> str:
    s = re.sub(r"[^a-z0-9_]+", "_", str(text or "").strip().lower()).strip("_")
    return s[:48] or "custom_eval"


def _opt_float(v: Any, lo: float = 0.0, hi: float = 1000.0) -> Optional[float]:
    if v in (None, "", "null"):
        return None
    f = float(v)
    return round(max(lo, min(hi, f)), 4)


def _opt_int(v: Any, lo: int = 0, hi: int = 10000) -> Optional[int]:
    if v in (None, "", "null"):
        return None
    return max(lo, min(hi, int(float(v))))


def sanitize_profile(raw: Dict[str, Any], *, builtin: bool = False) -> Dict[str, Any]:
    """Validate and normalize a prop firm evaluation profile dict."""
    if not isinstance(raw, dict):
        raise ValueError("Profile must be a JSON object")
    name = str(raw.get("name") or "").strip()
    firm = str(raw.get("firm") or "Custom Prop").strip()
    if not name:
        raise ValueError("Profile name is required")

    pid = _slug(raw.get("id") or f"{firm}_{name}")
    dd_type = str(raw.get("drawdown_type") or "static_initial").strip().lower()
    if dd_type not in VALID_DD_TYPES:
        raise ValueError(f"drawdown_type must be one of {sorted(VALID_DD_TYPES)}")

    daily_basis = str(raw.get("daily_dd_basis") or "max_balance_equity").strip().lower()
    if daily_basis not in VALID_DAILY_BASIS:
        raise ValueError(f"daily_dd_basis must be one of {sorted(VALID_DAILY_BASIS)}")

    raw_phases = raw.get("phases")
    if not isinstance(raw_phases, list) or not raw_phases:
        # Build phases from convenience fields p1_target/p2_target if omitted
        steps = max(1, min(4, int(raw.get("steps") or 2)))
        raw_phases = []
        defaults = [float(raw.get("p1_target_pct") or 8.0), float(raw.get("p2_target_pct") or 5.0), 5.0, 5.0]
        for idx in range(steps):
            raw_phases.append({
                "name": f"Phase {idx + 1}",
                "target_pct": defaults[idx],
                "min_days": int(raw.get("min_trading_days") or 0),
                "max_days": _opt_int(raw.get("max_days"), 1, 3650),
            })

    phases = []
    for idx, ph in enumerate(raw_phases[:4]):
        if not isinstance(ph, dict):
            continue
        t_pct = float(ph.get("target_pct") or 0.0)
        if t_pct <= 0 or t_pct > 200:
            raise ValueError(f"Phase {idx + 1} target_pct must be between 0 and 200")
        phases.append({
            "name": str(ph.get("name") or f"Phase {idx + 1}").strip(),
            "target_pct": round(t_pct, 3),
            "min_days": max(0, int(ph.get("min_days") or 0)),
            "max_days": _opt_int(ph.get("max_days"), 1, 3650),
        })
    if not phases:
        raise ValueError("At least 1 evaluation phase is required")

    max_dd = _opt_float(raw.get("max_dd_pct"), 0.5, 95.0)
    if max_dd is None:
        raise ValueError("max_dd_pct is required")

    daily_dd = _opt_float(raw.get("daily_dd_pct"), 0.25, 90.0)
    if daily_dd is None:
        daily_basis = "none"

    cons = _opt_float(raw.get("consistency_max_day_pct"), 5.0, 100.0)

    return {
        "id": pid,
        "name": name,
        "firm": firm,
        "category": str(raw.get("category") or ("custom" if not builtin else "cfd_fx")).strip().lower(),
        "builtin": bool(builtin),
        "account_size": float(max(500.0, float(raw.get("account_size") or 100000.0))),
        "leverage": max(1, min(1000, int(float(raw.get("leverage") or 100)))),
        "phases": phases,
        "funded_payout_target_pct": _opt_float(raw.get("funded_payout_target_pct"), 0.5, 100.0) or 5.0,
        "daily_dd_pct": daily_dd,
        "daily_dd_basis": daily_basis,
        "max_dd_pct": max_dd,
        "drawdown_type": dd_type,
        "trailing_locks_at_initial": bool(raw.get("trailing_locks_at_initial", dd_type != "static_initial")),
        "max_positions": _opt_int(raw.get("max_positions"), 1, 100),
        "max_risk_per_trade_pct": _opt_float(raw.get("max_risk_per_trade_pct"), 0.05, 50.0),
        "hedging_allowed": bool(raw.get("hedging_allowed", True)),
        "weekend_holding": bool(raw.get("weekend_holding", True)),
        "overnight_holding": bool(raw.get("overnight_holding", True)),
        "stop_loss_required": bool(raw.get("stop_loss_required", False)),
        "news_trade_window_min": max(0, min(240, int(float(raw.get("news_trade_window_min") or 0)))),
        "consistency_max_day_pct": cons,
        "challenge_fee_usd": float(max(0.0, float(raw.get("challenge_fee_usd") or 0.0))),
        "profit_split_pct": float(max(10.0, min(100.0, float(raw.get("profit_split_pct") or 80.0)))),
        "notes": str(raw.get("notes") or "").strip(),
    }


def _load_store_unlocked() -> Dict[str, Any]:
    if not _CUSTOM_FILE.exists():
        return {"overrides": [], "deleted": []}
    try:
        raw = json.loads(_CUSTOM_FILE.read_text(encoding="utf-8"))
        if isinstance(raw, list):
            return {"overrides": [sanitize_profile(p, builtin=False) for p in raw if isinstance(p, dict)], "deleted": []}
        if isinstance(raw, dict):
            ov = [sanitize_profile(p, builtin=bool(p.get("builtin"))) for p in (raw.get("overrides") or []) if isinstance(p, dict)]
            dl = [str(x).strip().lower() for x in (raw.get("deleted") or []) if str(x).strip()]
            return {"overrides": ov, "deleted": dl}
    except Exception:
        pass
    return {"overrides": [], "deleted": []}


def _save_store_unlocked(store_obj: Dict[str, Any]) -> None:
    _CUSTOM_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = _CUSTOM_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(store_obj, indent=2), encoding="utf-8")
    tmp.replace(_CUSTOM_FILE)


def list_profiles() -> List[Dict[str, Any]]:
    """Return all active prop firm profiles (built-ins with edits/deletes + custom profiles)."""
    with _LOCK:
        st_obj = _load_store_unlocked()
        deleted = set(st_obj["deleted"])
        ov_map = {p["id"].lower(): p for p in st_obj["overrides"]}
        out = []
        b_ids = set()
        for bp in BUILTIN_PROFILES:
            bid = bp["id"].lower()
            b_ids.add(bid)
            if bid in deleted:
                continue
            if bid in ov_map:
                edited = dict(ov_map[bid])
                edited["builtin"] = True
                edited["edited"] = True
                out.append(edited)
            else:
                out.append(copy.deepcopy(bp))
        for p in st_obj["overrides"]:
            pid = p["id"].lower()
            if pid not in b_ids and pid not in deleted:
                out.append(p)
        return out


def get_profile(profile_id: str) -> Optional[Dict[str, Any]]:
    pid = str(profile_id or "").strip().lower()
    for p in list_profiles():
        if p["id"].lower() == pid:
            return p
    return None


def upsert_custom_profile(raw: Dict[str, Any]) -> Dict[str, Any]:
    """Create a custom prop profile or edit an existing (built-in or custom) profile in place."""
    explicit_id = str(raw.get("id") or "").strip().lower()
    b_ids = {p["id"].lower() for p in BUILTIN_PROFILES}
    is_edit = bool(raw.get("is_edit")) or (explicit_id in b_ids)
    prof = sanitize_profile(raw, builtin=(explicit_id in b_ids))
    with _LOCK:
        if (not explicit_id) and (prof["id"].lower() in b_ids) and (not is_edit):
            prof["id"] = f"custom_{prof['id']}"
        st_obj = _load_store_unlocked()
        pid_low = prof["id"].lower()
        st_obj["deleted"] = [d for d in st_obj["deleted"] if d != pid_low]
        ov = st_obj["overrides"]
        idx = next((i for i, p in enumerate(ov) if p["id"].lower() == pid_low), None)
        if idx is None:
            ov.append(prof)
        else:
            ov[idx] = prof
        _save_store_unlocked(st_obj)
    return prof


def delete_custom_profile(profile_id: str) -> bool:
    """Delete any prop evaluation profile (built-in or custom)."""
    pid = str(profile_id or "").strip().lower()
    with _LOCK:
        b_ids = {p["id"].lower() for p in BUILTIN_PROFILES}
        st_obj = _load_store_unlocked()
        ov = st_obj["overrides"]
        kept = [p for p in ov if p["id"].lower() != pid]
        existed = len(kept) != len(ov) or (pid in b_ids and pid not in st_obj["deleted"])
        if not existed:
            return False
        st_obj["overrides"] = kept
        if pid in b_ids and pid not in st_obj["deleted"]:
            st_obj["deleted"].append(pid)
        _save_store_unlocked(st_obj)
    return True


def reset_profiles() -> List[Dict[str, Any]]:
    """Restore all built-in prop firm presets to defaults (preserving purely custom profiles)."""
    with _LOCK:
        b_ids = {p["id"].lower() for p in BUILTIN_PROFILES}
        st_obj = _load_store_unlocked()
        st_obj["deleted"] = []
        st_obj["overrides"] = [p for p in st_obj["overrides"] if p["id"].lower() not in b_ids]
        _save_store_unlocked(st_obj)
    return list_profiles()
