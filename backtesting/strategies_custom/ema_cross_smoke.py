"""
Smoke-test strategy: EMA(9) crosses EMA(21).
Fast EMA crosses above slow → BUY; below → SELL.
No real edge — used only to verify CraveReplayEA pipeline works end-to-end.
"""
import numpy as np
import pandas as pd
from backtesting.pipeline.strategies import Strategy, Signals, ParamSpec


class EmaCrossSmoke(Strategy):
    key   = "ema_cross_smoke"
    label = "EMA Cross (Smoke Test)"
    PARAMS = (
        ParamSpec("fast", 9,  3, 20, 1, "int"),
        ParamSpec("slow", 21, 10, 60, 1, "int"),
    )

    def generate(self, df: pd.DataFrame) -> Signals:
        fast = int(self.params["fast"])
        slow = int(self.params["slow"])
        n    = len(df)

        close = df["close"].to_numpy(float)
        ema_fast = pd.Series(close).ewm(span=fast, adjust=False).mean().to_numpy()
        ema_slow = pd.Series(close).ewm(span=slow, adjust=False).mean().to_numpy()

        direction = np.zeros(n, dtype=np.int8)
        conf      = np.zeros(n, dtype=float)
        grade     = np.zeros(n, dtype=np.int8)
        risk_dist = np.full(n, np.nan)

        for i in range(slow, n):
            if ema_fast[i] > ema_slow[i] and ema_fast[i - 1] <= ema_slow[i - 1]:
                direction[i] = 1
                conf[i]      = 80.0   # engine confidence scale is 0..100
                grade[i]     = 3      # 1=B+, 2=A, 3=A+
            elif ema_fast[i] < ema_slow[i] and ema_fast[i - 1] >= ema_slow[i - 1]:
                direction[i] = -1
                conf[i]      = 80.0   # engine confidence scale is 0..100
                grade[i]     = 3      # 1=B+, 2=A, 3=A+

        return Signals(direction=direction, conf=conf, grade=grade, risk_dist=risk_dist)
