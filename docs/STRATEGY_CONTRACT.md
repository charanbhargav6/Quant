# CRAVE Quant — Canonical Strategy Contract (`Strategy`)

Every strategy in CRAVE lives in `backtesting/strategies_custom/<id>.py` (registered in `State/strategies.json` via `core/strategy_registry.py`) and shares a single **backtest + live execution** engine.

## 1. Required Imports & AST Sandbox Rules

User-uploaded and AI-converted code passes Layer 1 static AST validation (`backtesting/pipeline/code_validator.py`) before execution:

- **Allowed imports:** `numpy`, `pandas`, `math`, `statistics`, `datetime`, `dataclasses`, `typing`, `collections`, `itertools`, `functools`, `abc`, `backtesting`, `backtesting.pipeline`, `backtesting.pipeline.strategies`.
- **Forbidden:** Do **NOT** include `from __future__ import annotations` (`__future__` is not in `ALLOWED_IMPORTS`), `os`, `sys`, `subprocess`, `socket`, `requests`, `pathlib`, `open`, `eval`, `exec`, `importlib`, `threading`, or dunder attribute writes.

## 2. Class Metadata Attributes

Declare metadata directly on your `Strategy` subclass (extracted automatically by AST on upload):

```python
from backtesting.pipeline.strategies import ParamSpec, Signals, Strategy

class MyQuantStrategy(Strategy):
    key = "my_quant_strategy"
    label = "My Quant Strategy"
    TIMEFRAME = "1h"            # "5m", "15m", "30m", "1h", "4h", "1d"
    MARKET = "forex"            # "auto", "forex", "gold", "crypto", "india", "us_stocks"
    INSTRUMENTS = ("EURUSD=X", "GBPUSD=X")
    AUX_SYMBOLS = ()            # e.g. ("XAGUSD=X",) if using generate_with_context()
    RISK_PER_TRADE = 1.0        # % risk per trade (0.1 .. 5.0)
    MAX_POSITIONS = 2
    GATE_POLICY = "agnostic"    # "agnostic" or "legacy"
    ALLOW_REVERSAL = False
    EOD_FLATTEN = False
    PARTIAL_STAGES = []         # or [{"r_level": 1.0, "close_pct": 50, "sl_move_to": "breakeven"}]
    EXECUTION_RULES = {
        "use_bias": False,
        "use_mtf": False,
        "use_legacy_gates": False,
        "enforce_kill_zones": False,
        "min_rr": 1.5,
        "max_open": 2,
    }
    PARAMS = (
        ParamSpec("lookback", 20, 10, 60, 5, "int"),
    )
    # Inside generate(): read parameters with `int(self.params.get("lookback", 20))`
```

## 3. `Signals` Contract (`generate(self, df)` or `generate_with_context(self, df, ctx)`)

Input `df` has a numeric `RangeIndex` (`0..n-1`) and columns: `time` (UTC timestamps), `open`, `high`, `low`, `close`, `volume` (plus `spread` if cached). **Never** use `df.index` for `.hour` or `.resample(...)` — always read timestamps from `pd.to_datetime(df["time"], utc=True)`. Return `Signals` initialized via `Signals.empty(len(df))` with numpy arrays of exact length `len(df)`:

- `direction`: `int8` array — `1` (long entry signal), `-1` (short entry signal), `0` (none).
- `conf`: `float64` array — confidence score in `0.0 .. 100.0` (note: default `min_confidence` is `40.0`, so emit `>= 60.0` on valid signals).
- `grade`: `int8` array — setup quality `1..3` (`1` = B+, `2` = A, `3` = A+; must be `>= 1` on entry bars).
- `risk_dist`: `float64` array — positive stop-loss distance in price units (`> 0` overrides `atr * sl_mult`).
- `tp_dist`: optional `float64` array (defaults to `None` in `Signals.empty(n)`; assign `out.tp_dist = ...` when used).
- `exit_signal`: optional `int8` array (defaults to `None`; assign `out.exit_signal = np.zeros(n, dtype=np.int8)` if used; `1` exits long, `-1` exits short, `2` exits either).

## 4. Strict Causality & Timestamp Rules

1. **No look-ahead:** Signal at bar `i` may ONLY use `df.iloc[:i+1]` (never `.shift(-k)`, centered rolling windows `center=True`, future highs/lows, or full-sample normalization). Every strategy is tested with `causality_check()`.
2. **Pandas 2/3/4 safe timestamps:** When working with nanosecond timestamps, always normalize via:
   ```python
   ts = pd.to_datetime(df["time"], utc=True).dt.tz_convert("UTC").dt.tz_localize(None).dt.as_unit("ns")
   t_ns = ts.to_numpy(dtype="int64")
   ```
3. **Causal HTF Swing / Pivot Indexing:** A swing pivot at HTF bar `i` with right-wing width `L` is NOT known until bar `i + L` closes:
   ```python
   avail_ns = ht_ns[i + L] + step_ns
   ```
4. **Live Parity (`detect_live_parity`):** Keep `GATE_POLICY in ("legacy", "agnostic")`, standard `additive_r` sizing, no custom partial arrays outside `PARTIAL_STAGES`, and if overriding `generate_with_context(self, df, ctx)`, declare every `aux` symbol in `AUX_SYMBOLS` using valid instrument symbols (`EURUSD=X`, `XAUUSD=X`, etc.).
