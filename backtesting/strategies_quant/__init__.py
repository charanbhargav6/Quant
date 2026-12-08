"""Quantitative alpha strategy library (volatility squeeze, cross-asset pairs, vol-targeted trend)."""

from .vol_breakout_squeeze import VolBreakoutSqueezeStrategy
from .cross_asset_pairs import CrossAssetPairsStrategy
from .fx_trend_carry import FxTrendVolTargetStrategy

__all__ = [
    "VolBreakoutSqueezeStrategy",
    "CrossAssetPairsStrategy",
    "FxTrendVolTargetStrategy",
]
