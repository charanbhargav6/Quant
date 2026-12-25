"""Deprecated compatibility shim for :mod:`core.account_endpoints` (one-release alias)."""
import warnings

warnings.warn(
    "core.account_endpoints_patch is deprecated; import core.account_endpoints instead.",
    DeprecationWarning,
    stacklevel=2,
)

from core.account_endpoints import (  # noqa: F401,E402
    _PENDING_ZERODHA_TTL_SECS,
    _pending_zerodha,
    _pending_zerodha_lock,
    _prune_pending_zerodha,
    _write_profile_env,
    complete_zerodha_login,
    encrypt_secret,
    register_account_routes,
    verify_and_connect,
)
from core.prop_firm_guard import FIRM_RULES  # noqa: F401,E402
