import os
import sys

sys.path.insert(0, os.path.abspath("D:/Desktop/engine"))

from backtesting.pipeline import data_store as ds
from backtesting.pipeline.engine import BacktestContext, summarize
from backtesting.pipeline.strategies import resolve

strat, _ = resolve("custom:custom_4c5a65eb")
for sym in ["BTCUSD", "ETHUSD", "SOLUSD"]:
    print(f"\nRunning {sym}...")
    bars, _, meta = ds.load_bars(sym, days=30, bar_minutes=60)
    if bars.empty:
        print(f"{sym} failed: no cached bars for {sym}")
        continue
    ctx = BacktestContext(bars, sym, strat, contract_size=meta.get("contract_size") or 1.0, bar_minutes=60)
    res = ctx.run(min_confidence=50, risk_per_trade=0.02)
    m = summarize(res["trades"], risk=0.02, ctx=ctx)
    print(f"{sym}: {m['trades']} trades | WR: {m['win_rate']} | Return: {m['return_pct']} | Exp: {m['expectancy_r']}")
