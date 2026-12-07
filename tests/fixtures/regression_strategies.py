"""Self-contained frozen strategies used ONLY by regression/unit test suites
to verify bit-identical backtest engine behavior against saved historical JSON fixtures.
These are intentionally decoupled from production runtime and not registered in the live strategy registry.
"""
import numpy as np
import pandas as pd

from backtesting.pipeline.strategies import ParamSpec, Signals, Strategy, _arr


def _ema(series: pd.Series, span: int) -> pd.Series:
    return series.ewm(span=span, adjust=False).mean()


def _wilder_atr(df: pd.DataFrame, period: int = 14) -> pd.Series:
    tr = pd.concat([
        df["high"] - df["low"],
        (df["high"] - df["close"].shift()).abs(),
        (df["low"] - df["close"].shift()).abs(),
    ], axis=1).max(axis=1)
    return tr.ewm(alpha=1.0 / period, adjust=False).mean()


def _adx(df: pd.DataFrame, period: int = 14) -> pd.Series:
    high, low = df["high"], df["low"]
    plus_dm = high.diff().clip(lower=0)
    minus_dm = (-low.diff()).clip(lower=0)
    mask = plus_dm > minus_dm
    plus_dm = plus_dm.where(mask, 0)
    minus_dm = minus_dm.where(~mask, 0)
    atr = _wilder_atr(df, period)
    plus_di = 100 * _ema(plus_dm, period) / atr.replace(0, np.nan)
    minus_di = 100 * _ema(minus_dm, period) / atr.replace(0, np.nan)
    dx = 100 * (plus_di - minus_di).abs() / (plus_di + minus_di).replace(0, np.nan)
    return _ema(dx, period)


def _rsi(series: pd.Series, period: int = 14) -> pd.Series:
    delta = series.diff()
    gain = delta.clip(lower=0).rolling(period).mean()
    loss = (-delta.clip(upper=0)).rolling(period).mean()
    rs = gain / loss.replace(0, np.nan)
    return 100 - (100 / (1 + rs))


def _keltner_channel(df: pd.DataFrame, ema_period: int = 20, atr_mult: float = 2.0, atr_period: int = 14):
    mid = _ema(df["close"], ema_period)
    atr = _wilder_atr(df, atr_period)
    return mid, mid + atr_mult * atr, mid - atr_mult * atr


def _stochastic_rsi(rsi_series: pd.Series, k_period: int = 14, d_period: int = 3) -> tuple:
    min_rsi = rsi_series.rolling(k_period).min()
    max_rsi = rsi_series.rolling(k_period).max()
    stoch_k = 100 * (rsi_series - min_rsi) / (max_rsi - min_rsi).replace(0, np.nan)
    stoch_d = stoch_k.rolling(d_period).mean()
    return stoch_k, stoch_d


class TrendPAParam(Strategy):
    key = "trend_pa"
    label = "Trend / Price-Action (regression fixture)"
    PARAMS = (
        ParamSpec("ema_fast", 9, 5, 15, 1, "int"), ParamSpec("ema_pull", 21, 13, 34, 2, "int"),
        ParamSpec("ema_mid", 50, 34, 89, 5, "int"), ParamSpec("ema_slow", 200, 120, 300, 20, "int"),
        ParamSpec("atr_period", 14, 8, 28, 2, "int"), ParamSpec("rsi_period", 14, 8, 28, 2, "int"),
        ParamSpec("adx_period", 14, 8, 28, 2, "int"), ParamSpec("kc_period", 20, 10, 40, 2, "int"),
        ParamSpec("kc_mult", 2.0, 1.0, 3.5, 0.25), ParamSpec("adx_min", 18, 10, 30, 2),
        ParamSpec("adx_strong", 25, 18, 35, 2.5), ParamSpec("adx_vstrong", 35, 28, 45, 2.5),
        ParamSpec("pb_lookback", 5, 2, 10, 1, "int"), ParamSpec("pb_dist", 1.5, 0.8, 2.5, 0.2),
        ParamSpec("bounce_tol", 0.002, 0.0005, 0.005, 0.0005),
        ParamSpec("rsi_buy_lo", 35, 25, 45, 3), ParamSpec("rsi_buy_hi", 75, 65, 85, 3),
        ParamSpec("rsi_sell_lo", 25, 15, 35, 3), ParamSpec("rsi_sell_hi", 65, 55, 75, 3),
        ParamSpec("body_strong", 0.6, 0.4, 0.8, 0.05), ParamSpec("vol_strong", 1.2, 0.9, 1.8, 0.1),
    )
    WARMUP = 200

    def generate(self, df) -> Signals:
        p = self.params
        n = len(df)
        c, o, h, l = (df[k] for k in ("close", "open", "high", "low"))
        ema_f = _ema(c, int(p["ema_fast"]))
        ema_p = _ema(c, int(p["ema_pull"]))
        ema_m = _ema(c, int(p["ema_mid"]))
        ema_s = _ema(c, int(p["ema_slow"]))
        atr = _wilder_atr(df, int(p["atr_period"]))
        rsi = _rsi(c, int(p["rsi_period"]))
        adx = _adx(df, int(p["adx_period"]))
        kc_mid, kc_up, kc_lo = _keltner_channel(df, int(p["kc_period"]), float(p["kc_mult"]), int(p["atr_period"]))
        sk, sd = _stochastic_rsi(rsi)
        dist = (c - ema_p) / atr.replace(0, np.nan)
        body = (c - o).abs() / (h - l).replace(0, np.nan)
        if "volume" in df.columns and df["volume"].sum() > 0:
            vr = df["volume"] / df["volume"].rolling(20).mean().replace(0, np.nan)
        else:
            vr = pd.Series(1.0, index=df.index)
        C, EP, EF, EM, ES = map(_arr, (c, ema_p, ema_f, ema_m, ema_s))
        A, R, X = _arr(atr), _arr(rsi), _arr(adx)
        KM, KU, KL = _arr(kc_mid), _arr(kc_up), _arr(kc_lo)
        SK, SD, D, B, V = _arr(sk), _arr(sd), _arr(dist), _arr(body), _arr(vr)
        sh = lambda a: np.concatenate([[np.nan], a[:-1]])
        pC, pEP, pEF, pEP2, pKM = sh(C), sh(EP), sh(EF), sh(EP), sh(KM)
        with np.errstate(invalid="ignore"):
            valid = (np.arange(n) >= self.WARMUP) & ~(np.isnan(EM) | np.isnan(ES) | np.isnan(A) | np.isnan(R) | np.isnan(X)) \
                    & (A != 0) & (X >= p["adx_min"])
            bull = (EM > ES) & (C > ES)
            bear = (EM < ES) & (C < ES)
            absd = np.abs(C - EP)
            win = int(p["pb_lookback"]) + 1
            pb = pd.Series(absd).rolling(win, min_periods=win).min().to_numpy() < p["pb_dist"] * A
            tol = p["bounce_tol"]
            b_bounce = (C > EP) & (pC <= pEP * (1 + tol))
            b_near = (np.abs(D) < 1.5) & (C > EP)
            b_cross = (EF > EP) & (pEF <= pEP2)
            b_kc = (C > KM) & (pC <= pKM)
            b_ok = pb & (b_bounce | b_near | b_cross | b_kc) & (R >= p["rsi_buy_lo"]) & (R <= p["rsi_buy_hi"])
            s_bounce = (C < EP) & (pC >= pEP * (1 - tol))
            s_near = (np.abs(D) < 1.5) & (C < EP)
            s_cross = (EF < EP) & (pEF >= pEP2)
            s_kc = (C < KM) & (pC >= pKM)
            s_ok = pb & (s_bounce | s_near | s_cross | s_kc) & (R >= p["rsi_sell_lo"]) & (R <= p["rsi_sell_hi"])
            common = 30 + 10 * (X > p["adx_strong"]) + 5 * (X > p["adx_vstrong"]) + 5 * (B > p["body_strong"]) + 5 * (V > p["vol_strong"])
            conf_b = common + np.where(b_bounce, 15, np.where(b_near, 10, 0)) + 10 * b_cross + 10 * b_kc \
                     + 5 * ((SK > SD) & (SK < 80)) + 5 * (C > KU)
            conf_s = common + np.where(s_bounce, 15, np.where(s_near, 10, 0)) + 10 * s_cross + 10 * s_kc \
                     + 5 * ((SK < SD) & (SK > 20)) + 5 * (C < KL)
        buy = valid & bull & b_ok
        sell = valid & bear & s_ok & ~buy
        out = Signals.empty(n)
        out.direction[buy] = 1
        out.direction[sell] = -1
        conf = np.where(buy, conf_b, np.where(sell, conf_s, 0.0))
        out.conf = np.minimum(conf, 100.0)
        out.grade = np.where(conf >= 70, 3, np.where(conf >= 55, 2, np.where(conf >= 40, 1, 0))).astype(np.int8)
        out.grade[out.direction == 0] = 0
        return out


class VolBreakoutParam(Strategy):
    key = "vol_breakout"
    label = "Volatility Breakout (regression fixture)"
    PARAMS = (
        ParamSpec("bb_period", 20, 10, 40, 2, "int"), ParamSpec("bb_std", 2.0, 1.0, 3.5, 0.25),
        ParamSpec("atr_period", 14, 8, 28, 2, "int"), ParamSpec("adx_period", 14, 8, 28, 2, "int"),
        ParamSpec("min_adx", 25, 15, 40, 2.5), ParamSpec("min_body_atr", 0.5, 0.2, 1.0, 0.1),
        ParamSpec("stop_atr", 1.2, 0.6, 2.4, 0.2), ParamSpec("rsi_long", 55, 50, 65, 2.5),
        ParamSpec("rsi_short", 45, 35, 50, 2.5),
    )
    WARMUP = 219

    def generate(self, df) -> Signals:
        p = self.params
        n = len(df)
        close, open_, high, low = (pd.to_numeric(df[k], errors="coerce") for k in ("close", "open", "high", "low"))
        bb = int(p["bb_period"])
        mid = close.rolling(bb).mean()
        std = close.rolling(bb).std()
        upper = mid + p["bb_std"] * std
        lower = mid - p["bb_std"] * std
        tr = pd.concat([high - low, (high - close.shift()).abs(), (low - close.shift()).abs()], axis=1).max(axis=1)
        atr = tr.ewm(alpha=1 / int(p["atr_period"]), adjust=False).mean()
        pdm = high.diff().clip(lower=0)
        mdm = (-low.diff()).clip(lower=0)
        m = pdm > mdm
        pdm = pdm.where(m, 0.0)
        mdm = mdm.where(~m, 0.0)
        a = 1 / int(p["adx_period"])
        pdi = 100 * pdm.ewm(alpha=a, adjust=False).mean() / atr.replace(0, np.nan)
        mdi = 100 * mdm.ewm(alpha=a, adjust=False).mean() / atr.replace(0, np.nan)
        dx = 100 * (pdi - mdi).abs() / (pdi + mdi).replace(0, np.nan)
        adx = dx.ewm(alpha=a, adjust=False).mean()
        dlt = close.diff()
        gain = dlt.clip(lower=0).ewm(alpha=1 / 14, adjust=False).mean()
        loss = (-dlt.clip(upper=0)).ewm(alpha=1 / 14, adjust=False).mean()
        rsi = 100 - 100 / (1 + gain / loss.replace(0, np.nan))
        C, O, U, L, A, X, R = map(_arr, (close, open_, upper, lower, atr, adx, rsi))
        sh = lambda v: np.concatenate([[np.nan], v[:-1]])
        pC, pU, pL = sh(C), sh(U), sh(L)
        with np.errstate(invalid="ignore"):
            finite = np.isfinite(C) & np.isfinite(O) & np.isfinite(U) & np.isfinite(L) & np.isfinite(pU) & np.isfinite(pL) \
                     & np.isfinite(A) & np.isfinite(X) & np.isfinite(R)
            body = np.abs(C - O)
            lb = (pC <= pU) & (C > U) & (C > O) & (R >= p["rsi_long"])
            sb = (pC >= pL) & (C < L) & (C < O) & (R <= p["rsi_short"])
            ok = finite & (np.arange(n) >= self.WARMUP) & (X >= p["min_adx"]) & (body >= p["min_body_atr"] * A) & (lb | sb)
            conf = np.minimum(95, np.floor(55 + np.minimum(25, np.maximum(0, X - p["min_adx"]))
                                           + np.minimum(15, np.maximum(0, body / A * 5))))
            rd = np.maximum(p["stop_atr"] * A, (U - L) * 0.25)
        out = Signals.empty(n)
        out.direction[ok & lb] = 1
        out.direction[ok & sb & ~lb] = -1
        d = out.direction != 0
        out.conf = np.where(d, conf, 0.0)
        out.grade = np.where(d, 3, 0).astype(np.int8)
        out.risk_dist = np.where(d, rd, np.nan)
        return out
