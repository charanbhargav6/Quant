"""
Meta-Labeling Bet-Sizing Filter (Lopez de Prado)
================================================
Trains a secondary classifier on primary strategy entry signals + causal bar
features using Purged K-Fold Cross-Validation (`purge_bars`, `embargo_bars`) to
predict `P(win)` (`r_multiple > 0`), outputting a continuous bet-sizing scalar
`size_mult` in [0.25, 1.50].
"""
from __future__ import annotations

import logging
import pickle
from pathlib import Path
from typing import Optional, Dict, Any, Tuple
import numpy as np
import pandas as pd

logger = logging.getLogger("crave.ml.meta_labeler")
META_MODEL_PATH = Path(__file__).parent / "models" / "meta_labeler.pkl"


def extract_bar_features(df: pd.DataFrame) -> pd.DataFrame:
    """Compute strictly causal bar-level features from OHLCV DataFrame."""
    cl = pd.to_numeric(df["close"], errors="coerce")
    hi = pd.to_numeric(df["high"], errors="coerce")
    lo = pd.to_numeric(df["low"], errors="coerce")
    op = pd.to_numeric(df["open"], errors="coerce")

    prev_c = cl.shift(1).fillna(cl)
    tr = pd.concat([hi - lo, (hi - prev_c).abs(), (lo - prev_c).abs()], axis=1).max(axis=1)
    atr14 = tr.ewm(alpha=1.0 / 14.0, adjust=False).mean()

    ema20 = cl.ewm(span=20, adjust=False).mean()
    ema50 = cl.ewm(span=50, adjust=False).mean()
    ret1 = cl.pct_change(1).fillna(0.0)
    ret5 = cl.pct_change(5).fillna(0.0)
    rvol20 = ret1.rolling(20, min_periods=5).std(ddof=1).fillna(0.0)
    rvol60 = ret1.rolling(60, min_periods=15).std(ddof=1).replace(0.0, np.nan)

    rng = (hi - lo).replace(0.0, np.nan)
    body_ratio = ((cl - op).abs() / rng).fillna(0.0)
    close_pos = ((cl - lo) / rng).fillna(0.5)

    feats = pd.DataFrame({
        "atr_pct": (atr14 / cl.replace(0.0, np.nan)).fillna(0.0),
        "vol_ratio": (rvol20 / rvol60).fillna(1.0),
        "dist_ema20": ((cl - ema20) / atr14.replace(0.0, np.nan)).fillna(0.0),
        "dist_ema50": ((cl - ema50) / atr14.replace(0.0, np.nan)).fillna(0.0),
        "ema_slope": ((ema20 - ema50) / atr14.replace(0.0, np.nan)).fillna(0.0),
        "ret1": ret1,
        "ret5": ret5,
        "body_ratio": body_ratio,
        "close_pos": close_pos,
    }, index=df.index)
    return feats.replace([np.inf, -np.inf], 0.0).fillna(0.0)


def purged_kfold_splits(n_samples: int, n_splits: int = 5, purge: int = 5, embargo: int = 5):
    """Yield (train_idx, test_idx) with purge before & embargo after each test fold."""
    idx = np.arange(n_samples)
    folds = np.array_split(idx, max(2, n_splits))
    for test_idx in folds:
        if len(test_idx) == 0:
            continue
        t_start, t_end = int(test_idx[0]), int(test_idx[-1])
        keep_mask = np.ones(n_samples, dtype=bool)
        p_lo = max(0, t_start - max(0, purge))
        e_hi = min(n_samples, t_end + max(0, embargo) + 1)
        keep_mask[p_lo:e_hi] = False
        train_idx = idx[keep_mask]
        if len(train_idx) >= 10:
            yield train_idx, test_idx


class _NumpyLogit:
    """Zero-dependency L2-regularized logistic regression fallback when sklearn is unavailable."""

    def __init__(self, lr: float = 0.2, steps: int = 300, l2: float = 1e-2):
        self.lr = lr
        self.steps = steps
        self.l2 = l2
        self.mu = None
        self.sd = None
        self.w = None
        self.b = 0.0

    def fit(self, X: np.ndarray, y: np.ndarray):
        self.mu = np.mean(X, axis=0)
        self.sd = np.where(np.std(X, axis=0) > 1e-9, np.std(X, axis=0), 1.0)
        Xs = (X - self.mu) / self.sd
        n, d = Xs.shape
        self.w = np.zeros(d, dtype=float)
        self.b = 0.0
        for _ in range(self.steps):
            z = np.clip(Xs @ self.w + self.b, -30.0, 30.0)
            p = 1.0 / (1.0 + np.exp(-z))
            err = p - y
            grad_w = (Xs.T @ err) / n + self.l2 * self.w
            grad_b = float(np.mean(err))
            self.w -= self.lr * grad_w
            self.b -= self.lr * grad_b
        return self

    def predict_proba(self, X: np.ndarray) -> np.ndarray:
        Xs = (X - self.mu) / self.sd
        z = np.clip(Xs @ self.w + self.b, -30.0, 30.0)
        p1 = 1.0 / (1.0 + np.exp(-z))
        return np.column_stack([1.0 - p1, p1])

    def predict(self, X: np.ndarray) -> np.ndarray:
        return (self.predict_proba(X)[:, 1] >= 0.5).astype(int)


def _make_meta_clf():
    try:
        from sklearn.ensemble import RandomForestClassifier
        return RandomForestClassifier(n_estimators=120, max_depth=4, min_samples_leaf=5, random_state=42)
    except ImportError:
        return _NumpyLogit()


class MetaLabeler:
    """Secondary meta-model predicting win probability for bet sizing."""

    def __init__(self, model_path: Optional[Path] = None):
        self.model_path = Path(model_path or META_MODEL_PATH)
        self.model = None
        self.feature_cols: list[str] = []
        self.cv_accuracy: Optional[float] = None
        self._load()

    def _load(self):
        if self.model_path.exists():
            try:
                with open(self.model_path, "rb") as f:
                    payload = pickle.load(f)
                self.model = payload.get("model")
                self.feature_cols = payload.get("feature_cols", [])
                self.cv_accuracy = payload.get("cv_accuracy")
            except Exception as e:
                logger.debug(f"[MetaLabeler] Load skipped: {e}")

    def fit_from_trades(
        self,
        df: pd.DataFrame,
        trades: list[dict],
        *,
        n_splits: int = 5,
        purge_bars: int = 5,
        embargo_bars: int = 5,
        save: bool = False,
    ) -> Dict[str, Any]:
        """Train meta-classifier on backtest trades `[{"i": bar_idx, "d": dir, "r": net_r}, ...]`."""
        if len(trades) < 30:
            return {"ok": False, "reason": f"Need >= 30 trades for meta-labeling (got {len(trades)})"}

        feats_df = extract_bar_features(df)
        rows, labels = [], []
        for t in sorted(trades, key=lambda x: int(x["i"])):
            j = int(t["i"])
            if 0 <= j < len(feats_df):
                r_vec = feats_df.iloc[j].to_dict()
                r_vec["signal_dir"] = float(t.get("d", 1))
                rows.append(r_vec)
                labels.append(1 if float(t.get("r", 0.0)) > 0.0 else 0)

        if len(rows) < 30 or len(set(labels)) < 2:
            return {"ok": False, "reason": "Insufficient class diversity or rows for meta-labeling"}

        X_df = pd.DataFrame(rows)
        y = np.asarray(labels, dtype=int)
        X = X_df.to_numpy(dtype=float)

        cv_scores = []
        for tr_i, te_i in purged_kfold_splits(len(X), n_splits=n_splits, purge=purge_bars, embargo=embargo_bars):
            clf = _make_meta_clf()
            clf.fit(X[tr_i], y[tr_i])
            preds = clf.predict(X[te_i])
            cv_scores.append(float(np.mean(preds == y[te_i])))

        final_clf = _make_meta_clf()
        final_clf.fit(X, y)

        self.model = final_clf
        self.feature_cols = list(X_df.columns)
        self.cv_accuracy = round(float(np.mean(cv_scores)), 4) if cv_scores else None

        if save:
            self.model_path.parent.mkdir(parents=True, exist_ok=True)
            with open(self.model_path, "wb") as f:
                pickle.dump({"model": self.model, "feature_cols": self.feature_cols, "cv_accuracy": self.cv_accuracy}, f)

        return {
            "ok": True,
            "samples": len(X),
            "positive_rate": round(float(y.mean()), 4),
            "purged_cv_accuracy": self.cv_accuracy,
            "folds": len(cv_scores),
        }

    def predict_bet_size(self, df: pd.DataFrame, signal_dir: int = 1, bar_idx: int = -1) -> Tuple[float, float]:
        """Return (win_probability, size_mult in [0.25, 1.50]). Falls back to (0.5, 1.0) if untrained."""
        if self.model is None or not self.feature_cols or df is None or df.empty:
            return 0.5, 1.0
        feats_df = extract_bar_features(df)
        row = feats_df.iloc[bar_idx].to_dict()
        row["signal_dir"] = float(signal_dir)
        x = np.array([[float(row.get(c, 0.0)) for c in self.feature_cols]], dtype=float)
        prob = float(self.model.predict_proba(x)[0][1])
        # Map prob 0.50 -> 1.0x, <0.50 -> down to 0.25x, >0.50 -> up to 1.50x
        size_mult = float(np.clip(1.0 + (prob - 0.5) * 2.0, 0.25, 1.50))
        return round(prob, 4), round(size_mult, 3)
