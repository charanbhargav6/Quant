"""
CRAVE v10.2 — Broker Router
==============================
Routes all trade execution to the correct broker based on the instrument's
exchange field in config.py.

ROUTING TABLE:
  binance  → data_agent.py Binance (existing, crypto futures)
  alpaca   → data_agent.py Alpaca (existing, forex/gold)
  alpaca   + asset_class in (stocks, indices) → alpaca_stocks_agent.py
  zerodha  → zerodha_agent.py (Indian markets)
  mt5      → mt5_agent.py (MetaTrader 5 demo & live accounts)
  yfinance → backtest data only, not routed to any live broker

The router also handles:
  - Pre-execution market checks (is market open?)
  - Earnings blackout enforcement for stocks
  - Circuit breaker checks for Indian stocks
  - PDT rule enforcement for US stocks
  - Share vs unit position sizing

USAGE:
  from brokers.broker_router import router

  result = router.execute(validated_signal, current_price)
  # Returns: {"status": "filled"/"blocked"/"failed", "trade_id": ...}
"""

import logging
from datetime import datetime, timezone
from typing import Optional

logger = logging.getLogger("crave.broker_router")


class BrokerRouter:

    def __init__(self):
        # Brokers loaded lazily — no crash on import
        self._alpaca_stocks = None
        self._zerodha       = None
        self._mt5           = None

    # ─────────────────────────────────────────────────────────────────────────
    # MAIN EXECUTE
    # ─────────────────────────────────────────────────────────────────────────

    def execute(self, validated: dict, current_price: float,
                is_paper: Optional[bool] = None) -> dict:
        """
        Route a validated signal directly to the configured exchange/broker agent.
        Paper-mode virtual ledger simulation has been removed.

        Pre-execution checks:
          1. Market open check (stocks only)
          2. Earnings blackout check (stocks with earnings_blackout=True)
          3. Circuit breaker check (Indian stocks)
          4. PDT rule check (US stocks, accounts < $25k)
          5. Share size calculation (stocks replace lot_size with shares)
        """
        if is_paper is True:
            return {"status": "blocked", "reason": "Paper trading has been removed; connect an MT5 Demo or Live broker account."}

        symbol   = validated.get("symbol", "UNKNOWN")
        from config.config import get_instrument, get_asset_class
        inst     = get_instrument(symbol)
        exchange = inst.get("exchange", "mt5")
        asset    = get_asset_class(symbol)

        # ── Pre-execution checks ──────────────────────────────────────────
        blocked, reason = self._pre_execution_checks(symbol, inst, asset, validated)
        if blocked:
            logger.warning(f"[Router] {symbol} blocked pre-execution: {reason}")
            return {"status": "blocked", "reason": reason}

        # ── Route to correct broker ───────────────────────────────────────
        if exchange == "mt5":
            return self._execute_mt5(validated, current_price)

        elif exchange == "binance":
            return self._execute_binance(validated, current_price)

        elif exchange == "alpaca":
            if asset in ("stocks", "indices", "etf"):
                return self._execute_alpaca_stocks(validated, current_price, inst)
            else:
                return self._execute_alpaca_existing(validated, current_price)

        elif exchange == "zerodha":
            return self._execute_zerodha(validated, current_price, inst)

        else:
            logger.error(f"[Router] Unknown exchange: {exchange} for {symbol}")
            return {"status": "failed", "reason": f"Unknown exchange: {exchange}"}

    # ─────────────────────────────────────────────────────────────────────────
    # PRE-EXECUTION CHECKS
    # ─────────────────────────────────────────────────────────────────────────

    def _pre_execution_checks(self, symbol: str, inst: dict,
                               asset: str, validated: dict) -> tuple:
        """
        Run all pre-execution checks. Returns (blocked: bool, reason: str).
        """
        # ── Market hours check ─────────────────────────────────────────────
        if asset in ("stocks", "indices") and inst.get("market") == "us_stocks":
            agent = self._get_alpaca_stocks()
            if not agent.is_market_open():
                return True, "US market is closed"

        if asset in ("stocks_india", "index_futures") and inst.get("market") == "india":
            now_h = datetime.now(timezone.utc).hour
            now_m = datetime.now(timezone.utc).minute
            now_t = now_h * 60 + now_m
            open_t  = 4 * 60        # 04:00 UTC = 09:30 IST
            close_t = 10 * 60       # 10:00 UTC = 15:30 IST
            if not (open_t <= now_t < close_t):
                return True, "NSE market is closed"

        # ── Earnings blackout (US stocks) ──────────────────────────────────
        if inst.get("earnings_blackout") and asset == "stocks":
            agent   = self._get_alpaca_stocks()
            blocked, reason = agent.is_earnings_blackout(symbol)
            if blocked:
                return True, reason

        # ── Circuit breaker (Indian stocks) ───────────────────────────────
        if asset in ("stocks_india", "index_futures"):
            agent = self._get_zerodha()
            ts    = inst.get("tradingsymbol", symbol)
            kx    = inst.get("kite_exchange", "NSE")
            if agent.is_authenticated() and agent.is_circuit_breaker_active(ts, kx):
                return True, f"{symbol} at circuit limit — cannot trade"

        # ── PDT rule (US stocks) ───────────────────────────────────────────
        if asset == "stocks":
            agent       = self._get_alpaca_stocks()
            equity      = agent.get_account_equity()
            pdt_ok, msg = agent.can_day_trade(equity)
            if not pdt_ok:
                return True, msg

        return False, "OK"

    def close_position(self, symbol: str, exchange: str = "",
                       ticket: Optional[int] = None,
                       partial_qty: Optional[float] = None) -> bool:
        """Route close request to the correct live broker (never blocked by WFO gates)."""
        if not exchange:
            from config.config import get_instrument
            exchange = get_instrument(symbol).get("exchange", "mt5")

        logger.info(
            f"[Router] Sending LIVE close command for {symbol} on {exchange} "
            f"(ticket={ticket}, partial_qty={partial_qty})"
        )
        close_kw = {"ticket": ticket, "crave_symbol": symbol}
        if partial_qty is not None:
            close_kw["volume"] = partial_qty
        try:
            if exchange == "mt5":
                agent = self._get_mt5()
                return agent.close_position(**close_kw)
            elif exchange == "alpaca":
                agent = self._get_alpaca_stocks()
                if partial_qty is not None:
                    return agent.close_position(symbol, partial_qty=partial_qty)
                return agent.close_position(symbol)
            elif exchange == "zerodha":
                agent = self._get_zerodha()
                return agent.close_position(symbol)
            elif exchange == "binance":
                from core import database_manager as _dbm
                from core.multi_tenant_broker_manager import get_multi_tenant_manager
                db = _dbm.db if getattr(_dbm, "db", None) is not None else _dbm.get_db()
                mgr = get_multi_tenant_manager(db)
                closed_any = False
                for acc in db.get_accounts():
                    if (acc.get("broker") or "").lower() == "binance" and acc.get("status") == "connected":
                        ag = mgr.get_agent(acc["id"])
                        if ag and ag.close_position(**close_kw):
                            closed_any = True
                if closed_any:
                    return True
                from brokers.binance_agent import BinanceAgent
                ag_fb = BinanceAgent()
                return ag_fb.close_position(**close_kw)
            else:
                logger.warning(f"[Router] Unknown exchange {exchange} for close_position")
                return False
        except Exception as e:
            logger.error(f"[Router] Live close failed for {symbol}: {e}")
            return False

    # ─────────────────────────────────────────────────────────────────────────
    # EXECUTION PATHS
    # ─────────────────────────────────────────────────────────────────────────

    def _active_broker_accounts(self, db, broker: str, strategy_id: str,
                                symbol: Optional[str] = None) -> list:
        """
        Shared multi-account filter for Zerodha/Binance, mirroring the
        pattern _execute_mt5 already uses: only 'connected' accounts of
        the right broker, with this strategy actually enabled for them.
        Centralized here so _execute_binance/_execute_zerodha don't each
        reimplement (and potentially drift on) the same filter logic.

        PHASE 5 FIX: previously only checked the account's own
        strategies_enabled toggle — a purely user-controlled preference.
        Nothing checked whether the strategy had actually PASSED
        walk-forward validation. A strategy correctly marked
        live_ready=False in core/strategy_registry.py (e.g. structure_silver,
        which degrades across folds and is flagged as likely overfit) could
        still be toggled on for a real account and would execute anyway.
        This now refuses at the execution gate regardless of the account's
        toggle — the account-level toggle can only narrow what's allowed,
        never expand past what's actually been validated.
        """
        import json
        from core.strategy_registry import is_live_ready

        try:
            _live_ok = is_live_ready(strategy_id, symbol=symbol)
        except TypeError:
            _live_ok = is_live_ready(strategy_id)
        if not _live_ok:
            logger.warning(
                f"[Router] Strategy '{strategy_id}' is not live_ready "
                f"(failed or pending walk-forward validation) — refusing "
                f"to execute for ANY {broker} account regardless of "
                f"per-account strategies_enabled settings."
            )
            return []

        accounts = db.get_accounts()
        result = []
        matching_broker_count = 0
        for acc in accounts:
            if (acc.get("broker") or "").lower() != broker:
                continue
            matching_broker_count += 1
            if acc["status"] != "connected":
                logger.debug(
                    f"[Router] {broker} account {acc.get('login')} matched "
                    f"broker but status={acc.get('status')!r} (need 'connected'), skipping."
                )
                continue
            try:
                enabled = json.loads(acc.get("strategies_enabled", '["all"]'))
            except Exception:
                enabled = ["all"]
            if "all" not in enabled and strategy_id not in enabled:
                logger.debug(f"[Router] Strategy {strategy_id} not enabled for account {acc.get('login')}, skipping.")
                continue
            result.append(acc)

        # FIX: this used to return an empty list here with ZERO logging when
        # no account matched broker+status at all (as opposed to matching
        # but having the wrong strategy enabled, which already logged at
        # DEBUG above). That silence was invisible in engine.log and made
        # two separate real failures (BTCUSDT/ETHUSDT misrouted to MT5
        # pre-fix, then a missing/misconfigured Binance account post-fix)
        # indistinguishable from "everything's fine, just not trading yet".
        if not result:
            if matching_broker_count == 0:
                logger.warning(
                    f"[Router] No account with broker='{broker}' found in "
                    f"accounts table at all — check the account was added "
                    f"and its 'broker' field matches exactly (case-insensitive)."
                )
            else:
                logger.warning(
                    f"[Router] {matching_broker_count} {broker} account(s) exist "
                    f"but none are both status='connected' and have "
                    f"strategy '{strategy_id}' enabled — check status/"
                    f"strategies_enabled fields for that account."
                )
        return result

    def _execute_binance(self, validated: dict, current_price: float) -> dict:
        """
        Route to BinanceAgent via MultiTenantBrokerManager, across all
        active Binance accounts. Consolidates what used to be a separate,
        disconnected path through ExecutionAgent/DataAgent's global-env
        Binance client — that client is still used for market data (see
        core/data_agent.py), but live order placement now goes through the
        same BinanceAgent class used to verify accounts at onboarding, so
        "verified" and "trading" are guaranteed to mean the same connection.
        """
        try:
            from core import database_manager as _dbm
            from core.multi_tenant_broker_manager import get_multi_tenant_manager

            db = _dbm.db if getattr(_dbm, "db", None) is not None else _dbm.get_db()
            mgr = get_multi_tenant_manager(db)
            strategy_id = validated.get("strategy_id", "")
            # BUGFIX: this used to read validated["node"], which is the
            # machine hostname (laptop/phone/aws from config.NODES), not a
            # strategy identifier. That meant is_live_ready() never matched
            # anything and silently blocked 100% of live trades for a week.
            # See core/strategy_registry.py's module docstring (INCIDENT).
            active_accounts = self._active_broker_accounts(db, "binance", strategy_id, symbol=validated.get("symbol"))

            if not active_accounts:
                return {"status": "failed", "reason": "No connected Binance accounts have this strategy enabled"}

            symbol    = validated["symbol"]
            direction = validated["direction"]
            sl        = validated["stop_loss"]
            tp        = validated.get("take_profit_2") or validated.get("take_profit")
            risk_pct  = validated.get("risk_pct", 1.0)

            any_success = False
            first_trade_id = None
            last_error = "No accounts attempted"

            for acc in active_accounts:
                agent = mgr.get_agent(acc["id"])
                if agent is None:
                    last_error = f"Account {acc.get('login')} unavailable (see logs)"
                    continue

                info = agent.get_account_info()
                eq_value = info["equity"] if info else 1000.0
                entry = validated.get("entry", current_price)
                lot_size = agent.calculate_lot_size(
                    symbol, eq_value, risk_pct, 0,
                    entry=entry, sl=sl,
                )
                if lot_size <= 0:
                    last_error = f"Lot size 0 for {symbol} on Binance account {acc.get('login')}"
                    logger.info(f"[Router] {last_error}")
                    continue

                _sid = validated.get("strategy_id") or "CRAVE"
                _grd = validated.get("grade", "?")
                _cmt = f"{_sid}|{_grd}"[:31]
                ticket = agent.place_order(
                    crave_symbol=symbol, direction=direction,
                    lot_size=lot_size, sl=sl, tp=tp,
                    comment=_cmt,
                    order_type=validated.get("order_type", "market"),
                    limit_price=validated.get("limit_price"),
                    post_only=validated.get("post_only", False),
                )

                if ticket:
                    any_success = True
                    import uuid
                    trade_id = str(uuid.uuid4())[:8].upper()
                    if first_trade_id is None:
                        first_trade_id = trade_id
                    from core.position_tracker import positions
                    positions.open({
                        **validated,
                        "trade_id": trade_id, "lot_size": lot_size,
                        "entry_price": current_price, "is_paper": False,
                        "exchange": "binance", "account_id": acc["id"],
                        "binance_order_id": ticket,
                        "signal_id": validated.get("signal_id"),
                    })
                else:
                    last_error = f"Account {acc.get('login')} order placement failed"

            if any_success:
                return {"status": "filled", "trade_id": first_trade_id}
            return {"status": "failed", "reason": last_error}

        except Exception as e:
            logger.error(f"[Router] Binance execution failed: {e}")
            return {"status": "failed", "reason": str(e)}

    @staticmethod
    def _alpaca_slippage_limit(symbol: str) -> float:
        s = str(symbol or "").upper()
        if any(x in s for x in ("BTC", "ETH", "SOL", "BNB", "XRP", "DOGE")):
            return 0.003
        if any(x in s for x in ("USD", "EUR", "GBP", "JPY", "AUD", "CAD", "CHF", "XAU", "XAG")):
            return 0.0003
        return 0.001

    def _execute_alpaca_existing(self, validated: dict,
                                   current_price: float) -> dict:
        """Route forex/gold directly through Alpaca client with slippage & bracket guards."""
        if not validated.get("approved", False):
            return {"status": "blocked", "reason": validated.get("reason", "Risk veto")}

        symbol = validated.get("symbol", "UNKNOWN")
        entry = validated.get("entry")
        if entry and float(entry) > 0:
            max_slip = self._alpaca_slippage_limit(symbol)
            if abs(float(current_price) - float(entry)) / float(entry) > max_slip:
                return {"status": "aborted", "reason": "Slippage too high."}

        try:
            from core.data_agent import DataAgent
            da = DataAgent()
            alpaca = getattr(da, "alpaca", None)
            if not alpaca:
                return {"status": "failed", "reason": "Alpaca client unavailable"}

            direction = str(validated.get("direction") or "").lower()
            side = "buy" if direction in ("buy", "long") else "sell"
            lot_size = validated.get("lot_size")
            sl_price = validated.get("stop_loss")
            tp2_price = validated.get("take_profit_2", validated.get("take_profit"))
            order_type = validated.get("order_type", "market")
            limit_px = validated.get("limit_price")

            order_kwargs = {
                "symbol": symbol,
                "qty": lot_size,
                "side": side,
                "time_in_force": "gtc",
            }
            if sl_price is not None and float(sl_price) > 0:
                order_kwargs["stop_loss"] = {"stop_price": str(round(float(sl_price), 4))}
            if tp2_price is not None and float(tp2_price) > 0:
                order_kwargs["take_profit"] = {"limit_price": str(round(float(tp2_price), 4))}
            if "stop_loss" in order_kwargs and "take_profit" in order_kwargs:
                order_kwargs["order_class"] = "bracket"
            elif "stop_loss" in order_kwargs:
                order_kwargs["order_class"] = "oto"

            if order_type == "limit" and limit_px:
                order = alpaca.submit_order(type="limit", limit_price=str(round(float(limit_px), 4)), **order_kwargs)
                fill_price = float(limit_px)
            else:
                order = alpaca.submit_order(type="market", **order_kwargs)
                fill_price = float(current_price)

            from core.position_tracker import positions
            import uuid
            trade_id = str(getattr(order, "id", "") or "") or str(uuid.uuid4())[:8].upper()
            positions.open({
                **validated,
                "trade_id": trade_id,
                "lot_size": lot_size,
                "entry": fill_price,
                "entry_price": fill_price,
                "is_paper": False,
                "exchange": "alpaca",
                "signal_id": validated.get("signal_id"),
            })

            return {
                "id": order.id,
                "trade_id": trade_id,
                "platform": "alpaca",
                "status": "filled",
                "fill_price": fill_price,
                "symbol": symbol,
                "direction": direction,
                "entry": fill_price,
                "sl": sl_price,
                "tp1": validated.get("take_profit_1"),
                "tp2": tp2_price,
                "rr": validated.get("rr_ratio", 2.0),
            }
        except Exception as e:
            logger.error(f"[Router] Alpaca execution failed: {e}")
            return {"status": "failed", "reason": str(e)}

    def _execute_alpaca_stocks(self, validated: dict, current_price: float,
                                 inst: dict) -> dict:
        """
        Route US stocks to AlpacaStocksAgent with share-based sizing.
        Replaces lot_size (units) with shares (integer) in the order.
        """
        try:
            agent  = self._get_alpaca_stocks()
            symbol = validated["symbol"]

            # Recalculate position size in shares
            equity     = agent.get_account_equity()
            risk_pct   = validated.get("risk_pct", 1.0)
            entry      = validated.get("entry", current_price)
            stop_loss  = validated.get("stop_loss")
            take_profit = validated.get("take_profit_2") or validated.get("take_profit")

            shares = agent.calculate_share_size(
                equity, risk_pct, entry, stop_loss
            )
            if shares <= 0:
                return {"status": "failed", "reason": "Share size calculation returned 0"}

            result = agent.place_order(
                symbol     = symbol,
                direction  = validated["direction"],
                shares     = shares,
                stop_loss  = stop_loss,
                take_profit = take_profit,
            )

            if result:
                # Register in position tracker
                import uuid
                trade_id = str(uuid.uuid4())[:8].upper()
                from core.position_tracker import positions
                positions.open({
                    **validated,
                    "trade_id":    trade_id,
                    "lot_size":    shares,
                    "entry_price": current_price,
                    "is_paper":    False,
                    "exchange":    "alpaca",
                    "signal_id":   validated.get("signal_id"),
                })
                return {"status": "filled", "trade_id": trade_id, "shares": shares}

            return {"status": "failed", "reason": "Order submission failed"}

        except Exception as e:
            logger.error(f"[Router] Alpaca stocks execution failed: {e}")
            return {"status": "failed", "reason": str(e)}

    def _execute_zerodha(self, validated: dict, current_price: float,
                          inst: dict) -> dict:
        """
        Route Indian stocks to ZerodhaAgent via MultiTenantBrokerManager,
        across all active Zerodha accounts. Replaces the single-account
        _get_zerodha() singleton — that path is still used by /api/india
        status endpoints (read-only, fine to stay singleton), but live
        order placement now goes per-account.
        """
        try:
            from config.config import get_lot_size
            from core import database_manager as _dbm
            from core.multi_tenant_broker_manager import get_multi_tenant_manager

            db = _dbm.db if getattr(_dbm, "db", None) is not None else _dbm.get_db()
            mgr = get_multi_tenant_manager(db)
            strategy_id = validated.get("strategy_id", "")
            # BUGFIX: this used to read validated["node"], which is the
            # machine hostname (laptop/phone/aws from config.NODES), not a
            # strategy identifier. That meant is_live_ready() never matched
            # anything and silently blocked 100% of live trades for a week.
            # See core/strategy_registry.py's module docstring (INCIDENT).
            active_accounts = self._active_broker_accounts(db, "zerodha", strategy_id, symbol=validated.get("symbol"))

            if not active_accounts:
                return {"status": "failed", "reason": "No connected Zerodha accounts have this strategy enabled"}

            symbol        = validated["symbol"]
            tradingsymbol = inst.get("tradingsymbol", symbol)
            kite_exchange = inst.get("kite_exchange", "NSE")
            lot_size      = get_lot_size(tradingsymbol)
            lots          = max(1, int(validated.get("lot_size", 1)))
            quantity      = lots * lot_size if lot_size > 1 else lots

            any_success = False
            first_trade_id = None
            last_error = "No accounts attempted"

            for acc in active_accounts:
                agent = mgr.get_agent(acc["id"])
                if agent is None:
                    # Most common cause: expired daily access token — see
                    # multi_tenant_broker_manager.py's needs_reauth status.
                    last_error = f"Account {acc.get('login')} unavailable (see logs / needs_reauth)"
                    continue

                result = agent.place_bracket_order(
                    tradingsymbol=tradingsymbol, direction=validated["direction"],
                    quantity=quantity, entry_price=validated.get("entry", current_price),
                    stop_loss=validated["stop_loss"],
                    target=validated.get("take_profit_2") or validated.get("take_profit"),
                    kite_exchange=kite_exchange,
                )

                if result:
                    any_success = True
                    import uuid
                    trade_id = str(uuid.uuid4())[:8].upper()
                    if first_trade_id is None:
                        first_trade_id = trade_id
                    from core.position_tracker import positions
                    positions.open({
                        **validated,
                        "trade_id": trade_id, "lot_size": quantity,
                        "entry_price": current_price, "is_paper": False,
                        "exchange": "zerodha", "account_id": acc["id"],
                        "signal_id": validated.get("signal_id"),
                    })
                else:
                    last_error = f"Account {acc.get('login')} order failed"

            if any_success:
                return {"status": "filled", "trade_id": first_trade_id, "quantity": quantity}
            return {"status": "failed", "reason": last_error}

        except Exception as e:
            logger.error(f"[Router] Zerodha execution failed: {e}")
            return {"status": "failed", "reason": str(e)}

    # ─────────────────────────────────────────────────────────────────────────
    # BROKER ACCESSORS (lazy)
    # ─────────────────────────────────────────────────────────────────────────

    def _get_alpaca_stocks(self):
        if self._alpaca_stocks is None:
            from brokers.alpaca_stocks_agent import get_alpaca_stocks
            self._alpaca_stocks = get_alpaca_stocks()
        return self._alpaca_stocks

    def _get_zerodha(self):
        if self._zerodha is None:
            from brokers.zerodha_agent import get_zerodha
            self._zerodha = get_zerodha()
        return self._zerodha

    def _get_mt5(self):
        if self._mt5 is None:
            from brokers.mt5_agent import get_mt5
            self._mt5 = get_mt5()
        return self._mt5

    def _execute_mt5(self, validated: dict, current_price: float) -> dict:
        """
        Route forex/gold/crypto to MetaTrader 5 across all active accounts.
        """
        try:
            agent = self._get_mt5()
            
            from core import database_manager as _dbm
            db = _dbm.db if getattr(_dbm, "db", None) is not None else _dbm.get_db()
            accounts = db.get_accounts()
            # BUG FIX: previously filtered only by status=="connected", which
            # meant a Zerodha/Binance account sharing this table would have
            # its login/password handed straight to MT5's connect() — silent
            # cross-broker credential mismatch. Now that `broker` is a real
            # column (see migrate_accounts_supervisor.py), filter by it too.
            active_accounts = [a for a in accounts
                                if a["status"] == "connected"
                                and (a.get("broker") or "mt5") == "mt5"]
            
            # If no DB accounts, fallback to single .env account
            if not active_accounts:
                active_accounts = [{"login": None, "password": None, "server": None, "strategies_enabled": '["all"]'}]

            strategy_id = validated.get("strategy_id", "")
            # BUGFIX: this used to read validated["node"], which is the
            # machine hostname (laptop/phone/aws from config.NODES), not a
            # strategy identifier. That meant is_live_ready() never matched
            # anything and silently blocked 100% of live trades for a week.
            # See core/strategy_registry.py's module docstring (INCIDENT).

            # PHASE 5 FIX: same gap as _active_broker_accounts() above — this
            # loop only ever checked the account's own strategies_enabled
            # toggle, never whether the strategy had actually passed
            # walk-forward validation. Refuse the whole batch up front if
            # it hasn't, same as the Zerodha/Binance path.
            from core.strategy_registry import is_live_ready
            try:
                _live_ok = is_live_ready(strategy_id, symbol=validated.get("symbol"))
            except TypeError:
                _live_ok = is_live_ready(strategy_id)
            if not _live_ok:
                logger.warning(
                    f"[Router] Strategy '{strategy_id}' is not live_ready — "
                    f"refusing MT5 execution for ANY account regardless of "
                    f"per-account strategies_enabled settings."
                )
                return {"status": "failed", "reason": f"Strategy '{strategy_id}' has not passed walk-forward validation"}

            first_success_trade_id = None
            first_fill_price = None
            first_ticket = None
            fills = []
            pending_orders = []
            any_success = False
            any_pending = False
            last_error = "MT5 not connected"

            for acc in active_accounts:
                if acc.get("id") and int(acc.get("risk_halted") or 0) == 1:
                    last_error = acc.get("halt_reason") or f"Account {acc.get('login')} risk-halted until manual reset"
                    logger.warning(f"[Router] Skipping halted account {acc.get('login')}: {last_error}")
                    continue

                # Check if this strategy is enabled for this account
                import json
                try:
                    enabled = json.loads(acc.get("strategies_enabled", '["all"]'))
                except Exception:
                    enabled = ["all"]
                
                # If not "all" and not explicitly enabled, skip this account
                if "all" not in enabled and strategy_id not in enabled:
                    logger.debug(f"[Router] Strategy {strategy_id} not enabled for account {acc.get('login')}, skipping.")
                    continue
                
                # Connect to this specific account
                # NOTE: acc["password"] is Fernet-encrypted at rest (core/secrets_vault.py)
                # since core/account_endpoints.py started writing accounts via
                # verify_and_connect(). Must decrypt before handing to MT5.
                #
                # FIX: decrypt_secret() previously ran uncaught inside this
                # per-account loop, so an InvalidToken on ONE account's
                # stored password (stale/rotated ACCOUNT_ENCRYPTION_KEY,
                # corrupted ciphertext) propagated out and aborted the
                # WHOLE batch, skipping every other account that might have
                # decrypted fine. Isolate it: log clearly what to check,
                # skip only this account, keep going.
                from core.secrets_vault import decrypt_secret
                try:
                    real_password = decrypt_secret(acc.get("password") or "")
                except Exception as e:
                    logger.error(
                        f"[Router] Could not decrypt stored password for MT5 "
                        f"account {acc.get('login')}: {type(e).__name__}: {e!r}. "
                        f"Likely ACCOUNT_ENCRYPTION_KEY doesn't match the key "
                        f"this password was originally encrypted with (env var "
                        f"changed/regenerated since onboarding?) — re-enter this "
                        f"account's credentials to re-encrypt under the current "
                        f"key. Skipping this account, trying any others."
                    )
                    last_error = f"Credential decrypt failed for {acc.get('login')}: {type(e).__name__}"
                    continue
                from brokers.mt5_agent import resolve_profile_terminal_path
                acc_term = resolve_profile_terminal_path(acc.get("profile"), acc.get("server"))
                if not agent.connect(login=acc.get("login"), password=real_password, server=acc.get("server"), terminal_path=acc_term):
                    logger.warning(f"[Router] MT5 login failed for account {acc.get('login')}")
                    continue

                symbol    = validated["symbol"]
                direction = validated["direction"]
                entry     = validated.get("entry", current_price)
                sl        = validated["stop_loss"]
                tp        = validated.get("take_profit_2") or validated.get("take_profit")

                equity   = agent.get_account_info()
                eq_value = equity["equity"] if equity else 10000
                if acc.get("id"):
                    dd_ok, dd_reason, _ = db.check_and_update_account_dd(acc["id"], eq_value)
                    if not dd_ok:
                        last_error = f"Account {acc.get('login')} halted: {dd_reason}"
                        logger.critical(f"[Router] {last_error}")
                        try:
                            from interfaces.telegram_interface import tg
                            tg.send(f"🚨 <b>ACCOUNT RISK HALT</b>\nAccount: {acc.get('login')}\n{dd_reason}")
                        except Exception:
                            pass
                        continue
                risk_pct = validated.get("risk_pct", 1.0)
                max_ml_mult = float(validated.get("max_minlot_risk_mult", 1.5))

                lot_size = agent.calculate_lot_size(
                    crave_symbol=symbol,
                    equity=eq_value,
                    risk_pct=risk_pct,
                    entry=entry,
                    sl=sl,
                    max_minlot_risk_mult=max_ml_mult,
                )
                if lot_size <= 0:
                    last_error = f"Lot size 0 for {symbol} on account {acc.get('login')} (below broker min or exceeds risk cap)"
                    logger.info(f"[Router] {last_error}")
                    continue

                _sid = validated.get("strategy_id") or "CRAVE"
                _grd = validated.get("grade", "?")
                _cmt = f"{_sid}|{_grd}"[:26]
                _acc_sig_id = f"{validated.get('signal_id')}:{acc.get('login')}" if validated.get("signal_id") else None
                result = agent.place_order(
                    crave_symbol=symbol,
                    direction=direction,
                    lot_size=lot_size,
                    sl=sl,
                    tp=tp or 0.0,
                    comment=_cmt,
                    signal_id=_acc_sig_id,
                    order_type_name=validated.get("order_type", "market"),
                    limit_price=validated.get("limit_price"),
                )

                _cap_risked = round(float(eq_value) * (float(risk_pct) / 100.0), 2)
                if result.get("status") == "filled":
                    import uuid
                    trade_id = str(uuid.uuid4())[:8].upper()

                    from core.position_tracker import positions
                    positions.open({
                        **validated,
                        "trade_id":       trade_id,
                        "entry":          result["fill_price"],
                        "entry_price":    result["fill_price"],
                        "lot_size":       result["volume"],
                        "capital_risked": _cap_risked,
                        "is_paper":       False,
                        "exchange":       "mt5",
                        "mt5_ticket":     result["ticket"],
                        "signal_id":      validated.get("signal_id"),
                        "account_login":  acc.get("login"),
                        "account_id":     acc.get("id"),
                    })

                    logger.info(
                        f"[Router] MT5 FILLED ✅ | {symbol} {direction.upper()} "
                        f"| Acc: {acc.get('login')} | Lot: {result['volume']} "
                        f"| Price: {result['fill_price']} | Ticket: {result['ticket']}"
                    )
                    any_success = True
                    fills.append({
                        "trade_id":       trade_id,
                        "fill_price":     result["fill_price"],
                        "volume":         result["volume"],
                        "ticket":         result["ticket"],
                        "account_login":  acc.get("login"),
                        "capital_risked": _cap_risked,
                    })
                    if not first_success_trade_id:
                        first_success_trade_id = trade_id
                        first_fill_price = result["fill_price"]
                        first_ticket = result["ticket"]
                elif result.get("status") == "pending":
                    from core.position_tracker import positions
                    pending_id = positions.add_pending({
                        **validated,
                        "order_type":     result.get("order_type", validated.get("order_type", "limit")),
                        "limit_price":    result.get("price", validated.get("limit_price")),
                        "lot_size":       result.get("volume", lot_size),
                        "capital_risked": _cap_risked,
                        "is_paper":       False,
                        "exchange":       "mt5",
                        "mt5_ticket":     result["ticket"],
                        "order_ticket":   result["ticket"],
                        "signal_id":      validated.get("signal_id"),
                        "account_login":  acc.get("login"),
                        "account_id":     acc.get("id"),
                    })
                    logger.info(
                        f"[Router] MT5 PENDING ⏳ | {symbol} {direction.upper()} "
                        f"| Acc: {acc.get('login')} | Lot: {result.get('volume', lot_size)} "
                        f"| Price: {result.get('price')} | OrderTicket: {result['ticket']}"
                    )
                    any_pending = True
                    pending_orders.append({
                        "pending_id":    pending_id,
                        "ticket":        result["ticket"],
                        "price":         result.get("price"),
                        "volume":        result.get("volume", lot_size),
                        "account_login": acc.get("login"),
                    })
                else:
                    last_error = result.get("reason", "unknown error")
                    logger.warning(f"[Router] MT5 order failed on acc {acc.get('login')}: {last_error}")

            if any_success:
                out = {
                    "status":     "filled",
                    "trade_id":   first_success_trade_id,
                    "fill_price": first_fill_price,
                    "mt5_ticket": first_ticket,
                    "fills":      fills,
                }
                if pending_orders:
                    out["pending_orders"] = pending_orders
                return out
            elif any_pending:
                return {
                    "status":         "pending",
                    "pending_id":     pending_orders[0]["pending_id"],
                    "mt5_ticket":     pending_orders[0]["ticket"],
                    "pending_orders": pending_orders,
                }
            else:
                return {"status": "failed", "reason": last_error}

        except Exception as e:
            # FIX: bare f"{e}" was rendering as an empty string for several
            # exception types (e.g. AttributeError on a None returned by
            # mt5.symbol_info()), which made every one of these failures
            # silently unattributable. Log the type + repr + full traceback
            # so the *actual* failure (bad symbol, invalid stops, no margin,
            # disconnected terminal, etc.) is visible instead of blank.
            logger.error(
                f"[Router] MT5 execution error: {type(e).__name__}: {e!r}",
                exc_info=True,
            )
            reason = f"{type(e).__name__}: {e}" if str(e) else type(e).__name__
            return {"status": "failed", "reason": reason}

    # ─────────────────────────────────────────────────────────────────────────
    # STATUS
    # ─────────────────────────────────────────────────────────────────────────

    def get_status_message(self) -> str:
        lines = ["📡 <b>BROKER STATUS</b>", "━━━━━━━━━━━━━━━"]

        # Existing brokers
        try:
            from core.data_agent import DataAgent
            da = DataAgent()
            lines.append(f"{'✅' if da.binance else '❌'} Binance: "
                         f"{'connected' if da.binance else 'not configured'}")
            lines.append(f"{'✅' if da.alpaca else '❌'} Alpaca: "
                         f"{'connected' if da.alpaca else 'not configured'}")
        except Exception:
            pass

        # US Stocks
        try:
            ag = self._get_alpaca_stocks()
            lines.append(f"{'✅' if ag.is_authenticated() else '❌'} Alpaca Stocks: "
                         f"{'connected' if ag.is_authenticated() else 'not configured'}")
        except Exception:
            lines.append("❌ Alpaca Stocks: error")

        # India
        try:
            zr = self._get_zerodha()
            lines.append(f"{'✅' if zr.is_authenticated() else '❌'} Zerodha: "
                         f"{'authenticated' if zr.is_authenticated() else 'needs daily login'}")
        except Exception:
            lines.append("❌ Zerodha: error")

        # MT5
        try:
            mt5 = self._get_mt5()
            lines.append(f"{'✅' if mt5.is_connected() else '❌'} MT5: "
                         f"{'connected' if mt5.is_connected() else 'not connected'}")
        except Exception:
            lines.append("❌ MT5: not available")

        return "\n".join(lines)


# ── Singleton ─────────────────────────────────────────────────────────────────
_router_instance: Optional[BrokerRouter] = None

def get_router() -> BrokerRouter:
    global _router_instance
    if _router_instance is None:
        _router_instance = BrokerRouter()
    return _router_instance

router = get_router
# Compatibility alias for older deployed close-path callers.
get_broker_router = get_router
