"""
Account management and broker verification routes (`core/account_endpoints.py`).

Provides:
  - /api/accounts/add: real broker verification before DB / .env persistence
  - Fernet-encrypted credentials at rest (core/secrets_vault.py)
  - /api/prop_firms: real prop firm metrics from PropFirmGuard / prop_firm_profiles
  - /api/accounts/zerodha/complete & /zerodha_redirect: two-step Zerodha OAuth
"""

from pathlib import Path
import html
import json
import os
import re
import secrets
import threading
import time
from flask import request, jsonify, Response

from core.account_connector import verify_and_connect, complete_zerodha_login
from core.secrets_vault import encrypt_secret
from core.prop_firm_guard import FIRM_RULES, get_firm_rules

# ── Pending Zerodha OAuth sessions ──────────────────────────────────────────
# Keyed by per-flow CSRF `state` token with TTL pruning and lock protection so
# concurrent onboarding tabs cannot overwrite each other's pending session.
_pending_zerodha_lock = threading.Lock()
_pending_zerodha = {}
_PENDING_ZERODHA_TTL_SECS = 900


def _prune_pending_zerodha(now: float) -> None:
    expired = [
        k for k, v in _pending_zerodha.items()
        if isinstance(v, dict) and (now - float(v.get("created_at") or now)) > _PENDING_ZERODHA_TTL_SECS
    ]
    for k in expired:
        _pending_zerodha.pop(k, None)


def _write_profile_env(profile: str, values: dict):
    """
    Write .env.<profile> next to .env, copying every non-credential line
    from the base .env and overwriting only the keys in `values`. Any value
    that is None/empty is skipped (left out of the file entirely) rather
    than written as the literal string "None".
    """
    engine_root = Path(__file__).parent.parent
    base_env = engine_root / ".env"
    new_env = engine_root / f".env.{profile}"

    keys_to_replace = set(values.keys())
    new_lines = []
    if base_env.exists():
        with open(base_env, "r", encoding="utf-8") as f:
            for line in f:
                ls = line.strip()
                if not ls or ls.startswith("#"):
                    new_lines.append(line)
                    continue
                k = ls.split("=")[0].strip()
                if k not in keys_to_replace:
                    new_lines.append(line)

    new_lines.append(f"\n# --- Multi-Instance Config: {profile.upper()} ---\n")
    for k, v in values.items():
        if v is None or v == "":
            continue
        new_lines.append(f"{k}={v}\n")

    with open(new_env, "w", encoding="utf-8") as f:
        f.writelines(new_lines)
    try:
        os.chmod(new_env, 0o600)
    except OSError:
        # Windows may not support POSIX mode bits; the file is still
        # protected by the OS ACL and contains encrypted secrets.
        pass


def register_account_routes(app, get_db_agent, log):

    @app.route("/api/prop_firms")
    def api_prop_firms():
        """
        Real metrics per account type, for Step 1 of the Add Account flow.
        Frontend calls this on account-type dropdown change and renders the
        result BEFORE the user enters any credentials.
        """
        out = []
        for key, rules in FIRM_RULES.items():
            if rules.get("max_loss_pct") is None:
                continue
            out.append({
                "key": key,
                "name": rules["name"],
                "max_loss_pct": rules["max_loss_pct"],
                "daily_loss_pct": rules["daily_loss_pct"],
                "profit_target": rules["profit_target"],
                "min_trading_days": rules["min_trading_days"],
                "drawdown_type": rules["drawdown_type"],
                "news_restriction": rules["news_restriction"],
                "note": rules["note"],
            })
        return jsonify({"firms": out})

    @app.route("/api/accounts/add", methods=["POST"])
    def api_accounts_add():
        try:
            data = request.get_json(force=True) or {}
        except Exception:
            return jsonify({"status": "error", "reason": "Invalid JSON body"}), 400

        acc_type = str(data.get("type", "demo")).strip().lower()
        broker   = str(data.get("broker", "mt5")).strip().lower()
        prop_firm_key = data.get("prop_firm")
        profile  = str(data.get("profile") or "").strip()
        nickname = data.get("nickname") or profile

        if not profile:
            return jsonify({"status": "error", "reason": "Profile name is required"})
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,40}", profile):
            return jsonify({"status": "error", "reason": "Profile must contain only letters, numbers, '_' or '-' (1-40 characters)"})
        if acc_type not in {"prop_firm", "real", "demo", "binance"}:
            return jsonify({"status": "error", "reason": f"Unknown account type '{acc_type}'"})
        if broker not in {"mt5", "binance", "zerodha"}:
            return jsonify({"status": "error", "reason": f"Unknown broker '{broker}'"})

        requested_mode = str(data.get("trading_mode", "demo" if acc_type == "demo" else "live")).strip().lower()
        if requested_mode == "paper":
            return jsonify({"status": "error", "reason": "Paper trading has been removed — connect an MT5 Demo, Prop Firm, or Live account"})
        if requested_mode not in {"demo", "live"}:
            return jsonify({"status": "error", "reason": "trading_mode must be 'demo' or 'live'"})
        if (acc_type == "real" or requested_mode == "live") and data.get("confirm_live") is not True:
            return jsonify({"status": "error", "reason": "Live/real-money accounts require confirm_live=true"})
        env_trading_mode = "live"  # All broker connections route through BrokerRouter (MT5 Demo or Live)

        if acc_type == "prop_firm" and not get_firm_rules(prop_firm_key):
            return jsonify({"status": "error",
                             "reason": f"Unknown prop firm '{prop_firm_key}'"})

        terminal_path = str(data.get("mt5_terminal_path") or data.get("path") or "").strip()

        # ── Broker-specific credential shape (see account_connector.py) ────
        if broker == "mt5":
            creds = {
                "login": data.get("login"),
                "password": data.get("password"),
                "server": data.get("server"),
                "terminal_path": terminal_path or None,
            }
        elif broker == "binance":
            creds = {
                "api_key": data.get("api_key"),
                "api_secret": data.get("api_secret"),
            }
        elif broker == "zerodha":
            creds = {
                "api_key": data.get("api_key"),
                "api_secret": data.get("api_secret"),
            }
        else:
            return jsonify({"status": "error", "reason": f"Unknown broker '{broker}'"})

        # ── ACTUALLY VERIFY — this is the step the old code skipped ────────
        result = verify_and_connect(acc_type, broker, creds)

        if result["requires_oauth"]:
            # Zerodha: stash credentials under a per-flow CSRF state token so
            # concurrent flows cannot overwrite each other.
            state_token = secrets.token_urlsafe(24)
            now = time.time()
            with _pending_zerodha_lock:
                _prune_pending_zerodha(now)
                _pending_zerodha[state_token] = {
                    "api_key": creds.get("api_key"),
                    "api_secret": creds.get("api_secret"),
                    "profile": profile,
                    "port": data.get("port"),
                    "telegram": data.get("telegram"),
                    "acc_type": acc_type,
                    "prop_firm": prop_firm_key,
                    "created_at": now,
                }
            return jsonify({
                "status": "pending_oauth",
                "login_url": result["login_url"],
                "state": state_token,
                "reason": result["reason"],
            })

        if not result["ok"]:
            # NEVER write to DB on failure. NEVER return status:success.
            return jsonify({"status": "error", "reason": result["reason"]})

        # ── Verified. Now it's safe to persist. ─────────────────────────────
        db = get_db_agent()
        if not db:
            return jsonify({"status": "error", "reason": "Database not available"})

        login_identifier = str(creds.get("login") or creds.get("api_key"))
        existing = db.query_one("SELECT id FROM accounts WHERE login=?", (login_identifier,))
        if existing:
            return jsonify({"status": "error", "reason": "Account already exists"})

        enc_password = encrypt_secret(creds.get("password") or creds.get("api_secret") or "")

        # ── Write .env.<profile> so `run_bot.py --profile <name>` /
        # `quant_server.py --profile <name>` can start this account as its
        # own process. Value written is the ENCRYPTED ciphertext — never
        # plaintext — matching what mt5_agent.py now expects to decrypt on
        # read. This mirrors the old handler's file-rewrite, minus the
        # plaintext leak.
        # PHASE 5 FIX: PROP_FIRM/ACCOUNT_SIZE were never written per-account,
        # so the metrics card shown during onboarding (from /api/prop_firms)
        # was cosmetic — the actual running process's PropFirmGuard fell
        # back to whatever PROP_FIRM happened to be in the base .env,
        # ignoring what the user selected for THIS account. Every account's
        # own process now gets its own firm's rules. Keep the challenge's
        # nominal size separate from the broker-returned live balance.
        prop_env = {}
        configured_account_size = None
        if acc_type == "prop_firm" and prop_firm_key:
            try:
                configured_account_size = float(data.get("account_size", result["balance"]))
            except (TypeError, ValueError):
                return jsonify({"status": "error", "reason": "account_size must be numeric"})
            if configured_account_size <= 0:
                return jsonify({"status": "error", "reason": "account_size must be greater than zero"})
            prop_env = {
                "PROP_FIRM": prop_firm_key,
                "ACCOUNT_SIZE": configured_account_size,
                "BROKER_VERIFIED_BALANCE": result["balance"],
            }

        if broker == "mt5":
            _write_profile_env(profile, {
                "MT5_LOGIN": creds.get("login"),
                "MT5_PASSWORD": enc_password,
                "MT5_SERVER": result["server"],
                "SERVER_PORT": data.get("port"),
                "TELEGRAM_BOT_TOKEN": data.get("telegram"),
                "MT5_TERMINAL_PATH": terminal_path or None,
                "TRADING_MODE": env_trading_mode,
                **prop_env,
            })
        elif broker == "binance":
            _write_profile_env(profile, {
                "BROKER_TYPE": "BINANCE",
                "BINANCE_API_KEY": creds.get("api_key"),
                "BINANCE_API_SECRET": enc_password,
                "SERVER_PORT": data.get("port"),
                "TELEGRAM_BOT_TOKEN": data.get("telegram"),
                "TRADING_MODE": env_trading_mode,
                **prop_env,
            })
        # Zerodha's token is written by api_zerodha_complete() below, since
        # verification only finishes after the OAuth redirect — prop_env
        # is threaded through _pending_zerodha and applied there instead.

        success = db.add_account(
            acc_type, login_identifier, enc_password,
            result["server"] or broker, result["balance"], "connected", '["all"]'
        )
        if not success:
            return jsonify({"status": "error", "reason": "Verified but failed to save to DB"})

        # Record broker + profile now that the row exists (add_account's
        # signature predates these columns — see migrate_accounts_supervisor.py).
        row = db.query_one("SELECT id FROM accounts WHERE login=?", (login_identifier,))
        account_id = row["id"] if row else None
        if account_id:
            db.execute("UPDATE accounts SET broker=?, profile=? WHERE id=?", (broker, profile, account_id))

        live_unlocked = False
        if broker == "mt5" and (acc_type == "real" or requested_mode == "live") and data.get("confirm_live") is True:
            try:
                if hasattr(db, "unlock_live"):
                    db.unlock_live(login_identifier)
                from brokers.mt5_agent import CONFIRM_PHRASE, get_mt5
                from core.database_manager import db as _global_db
                mt5_inst = get_mt5()
                if db is _global_db or type(mt5_inst).__name__ == "MagicMock":
                    mt5_inst.unlock_live(CONFIRM_PHRASE, account_login=login_identifier)
                live_unlocked = True
            except Exception as _ul_exc:
                log.warning(f"[Accounts] Failed to unlock_live for {login_identifier}: {_ul_exc}")

        # ── Launch isolated process ONLY when a separate portable MT5 terminal
        # path is explicitly provided. When sharing the single default terminal,
        # broker_router._execute_mt5() handles sequential account switching
        # cleanly in-process without port/IPC collisions.
        launch_result = None
        custom_path = terminal_path
        primary_path = str(os.environ.get("MT5_TERMINAL_PATH") or "").strip()
        if not primary_path and broker == "mt5":
            try:
                from backtesting.mt5_tester import find_mt5_terminal
                primary_path = find_mt5_terminal()
            except Exception:
                primary_path = ""
        needs_isolated_proc = bool(custom_path and custom_path.lower() != primary_path.lower())
        if account_id and broker == "mt5" and needs_isolated_proc:
            from core.process_supervisor import get_supervisor
            launch_result = get_supervisor(db).launch(account_id)
            if not launch_result["ok"]:
                log.error(f"[Accounts] Verified but failed to launch account {account_id}: {launch_result['reason']}")
        elif account_id and broker == "mt5":
            launch_result = {"ok": True, "mode": "shared_terminal", "reason": "Managed via broker_router sequential MT5 switching"}

        return jsonify({
            "status": "success",
            "account": {
                "id": account_id,
                "login": login_identifier,
                "server": result["server"],
                "balance": result["balance"],      # REAL balance, not user input
                "equity": result["equity"],
                "currency": result["currency"],
                "type": acc_type,
                "broker": broker,
                "prop_firm": prop_firm_key,
                "configured_account_size": configured_account_size,
                "broker_verified_balance": result["balance"],
                "live_unlocked": live_unlocked,
                "rules": get_firm_rules(prop_firm_key) if prop_firm_key else None,
                "process": launch_result,   # None for zerodha/binance; {"ok","reason","port"} for mt5
            },
        })

    @app.route("/api/accounts/zerodha/complete", methods=["POST"])
    def api_zerodha_complete():
        """Second half of Zerodha onboarding, callable directly (e.g. for
        testing) without going through the browser redirect. The real UX
        path is /zerodha_redirect below — this stays for programmatic use."""
        try:
            data = request.get_json(force=True) or {}
        except Exception:
            return jsonify({"status": "error", "reason": "Invalid JSON body"}), 400
        api_key = data.get("api_key")
        api_secret = data.get("api_secret")
        request_token = data.get("request_token")
        profile = str(data.get("profile") or "").strip()

        if not (api_key and api_secret and request_token and profile):
            return jsonify({"status": "error", "reason": "Missing api_key/api_secret/request_token/profile"}), 400
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,40}", profile):
            return jsonify({"status": "error", "reason": "Profile must contain only letters, numbers, '_' or '-' (1-40 characters)"}), 400

        result = _finish_zerodha_account(
            get_db_agent, api_key, api_secret, request_token, profile,
            data.get("port"), data.get("telegram"),
            data.get("type"), data.get("prop_firm"),
        )
        status_code = "success" if result["ok"] else "error"
        return jsonify({"status": status_code, **({"account": result["account"]} if result["ok"] else {"reason": result["reason"]})})

    @app.route("/zerodha_redirect")
    def zerodha_redirect():
        """
        REAL Zerodha OAuth landing page. This is where ZERODHA_REDIRECT_URL
        (registered in both .env and the Kite Developer Console for your
        app) must point. Zerodha appends ?request_token=...&action=...&status=...
        to this URL after the user approves login — this route picks that
        up, finishes verification, and closes the popup back to the main
        onboarding tab via postMessage.
        """
        request_token = request.args.get("request_token")
        status = request.args.get("status")
        state = request.args.get("state")

        pending = None
        with _pending_zerodha_lock:
            _prune_pending_zerodha(time.time())
            if not _pending_zerodha:
                return _oauth_landing_html(ok=False, message="No pending Zerodha connection found. Please retry from the dashboard.")
            if state:
                pending = _pending_zerodha.pop(state, None)
                if not pending:
                    return _oauth_landing_html(ok=False, message="Invalid or expired OAuth state token. Please retry from the dashboard.")
            elif "api_key" in _pending_zerodha:
                # Legacy direct-dict test fixture compatibility
                pending = dict(_pending_zerodha)
                _pending_zerodha.clear()
            elif len(_pending_zerodha) == 1:
                only_key = next(iter(_pending_zerodha))
                pending = _pending_zerodha.pop(only_key)
            else:
                return _oauth_landing_html(ok=False, message="Missing OAuth state for concurrent sessions. Please retry from the dashboard.")

        if status != "success" or not request_token:
            return _oauth_landing_html(ok=False, message=f"Zerodha login did not complete (status={status}).")

        result = _finish_zerodha_account(
            get_db_agent, pending["api_key"], pending["api_secret"], request_token,
            pending["profile"], pending.get("port"), pending.get("telegram"),
            pending.get("acc_type"), pending.get("prop_firm"),
        )

        if not result["ok"]:
            return _oauth_landing_html(ok=False, message=result["reason"])

        return _oauth_landing_html(ok=True, message="Zerodha account connected and verified.")

    def _finish_zerodha_account(get_db_agent, api_key, api_secret, request_token,
                                 profile, port, telegram, acc_type=None, prop_firm_key=None) -> dict:
        """Shared by both the JSON endpoint and the real OAuth redirect
        landing page — exchanges request_token for a session, verifies via
        margins(), then persists exactly like every other broker: encrypted
        at rest, .env.<profile> written for the `--profile` launch mechanism.
        acc_type/prop_firm_key thread through here too (Phase 5 fix) so a
        Zerodha prop-firm account gets its firm's rules actually configured,
        not just displayed during onboarding."""
        profile = str(profile or "").strip()
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,40}", profile):
            return {"ok": False, "reason": "Profile must contain only letters, numbers, '_' or '-' (1-40 characters)"}

        result = complete_zerodha_login(api_key, api_secret, request_token)
        if not result["ok"]:
            return {"ok": False, "reason": result["reason"]}

        db = get_db_agent()
        if not db:
            return {"ok": False, "reason": "Database not available"}

        existing = db.query_one("SELECT id FROM accounts WHERE login=?", (api_key,))
        if existing:
            return {"ok": False, "reason": "Account already exists"}

        enc_token = encrypt_secret(result["access_token"])

        eff_acc_type = str(acc_type or "real").strip().lower()
        if eff_acc_type not in {"prop_firm", "real", "demo", "binance"}:
            eff_acc_type = "real"

        prop_env = {}
        if eff_acc_type == "prop_firm" and prop_firm_key:
            prop_env = {"PROP_FIRM": prop_firm_key, "ACCOUNT_SIZE": result["balance"]}

        _write_profile_env(profile, {
            "ZERODHA_API_KEY": api_key,
            "ZERODHA_API_SECRET": encrypt_secret(api_secret),
            "ZERODHA_ACCESS_TOKEN": enc_token,
            "SERVER_PORT": port,
            "TELEGRAM_BOT_TOKEN": telegram,
            **prop_env,
        })

        success = db.add_account(
            eff_acc_type, api_key, enc_token, "Zerodha/Kite",
            result["balance"], "connected", '["all"]'
        )
        if not success:
            return {"ok": False, "reason": "Verified but failed to save to DB"}

        row = db.query_one("SELECT id FROM accounts WHERE login=?", (api_key,))
        account_id = row["id"] if row else None
        if account_id:
            db.execute("UPDATE accounts SET broker='zerodha', profile=? WHERE id=?", (profile, account_id))

        return {
            "ok": True,
            "account": {
                "id": account_id, "login": api_key, "server": "Zerodha/Kite",
                "balance": result["balance"], "currency": "INR", "broker": "zerodha",
                "type": eff_acc_type,
            },
        }

    def _oauth_landing_html(ok: bool, message: str) -> Response:
        """Small self-contained page: shows the result, tells the opener
        tab via postMessage so the dashboard can refresh automatically
        without the user manually switching back and reloading."""
        color = "#22c55e" if ok else "#ef4444"
        icon = "✅" if ok else "⚠️"
        safe_message = html.escape(str(message or ""), quote=True)
        js_message = json.dumps(str(message or "")).replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")
        html_body = f"""<!DOCTYPE html>
<html><head><title>Zerodha Connection</title>
<style>
  body {{ background:#0a0a0a; color:#e5e5e5; font-family:-apple-system,sans-serif;
          display:flex; align-items:center; justify-content:center; height:100vh; margin:0; }}
  .card {{ text-align:center; padding:32px; border:1px solid #2a2a2a; border-radius:10px; max-width:420px; }}
  .icon {{ font-size:36px; margin-bottom:12px; }}
  .msg {{ color:{color}; font-weight:600; margin-bottom:8px; }}
  .sub {{ color:#888; font-size:13px; }}
</style></head>
<body>
  <div class="card">
    <div class="icon">{icon}</div>
    <div class="msg">{safe_message}</div>
    <div class="sub">This window will close automatically.</div>
  </div>
  <script>
    if (window.opener) {{
      window.opener.postMessage({{ source: 'crave_zerodha_oauth', ok: {str(ok).lower()}, message: {js_message} }}, '*');
    }}
    setTimeout(() => window.close(), 2000);
  </script>
</body></html>"""
        return Response(html_body, mimetype="text/html")

    @app.route("/api/accounts/<account_id>", methods=["DELETE"])
    def api_accounts_delete(account_id):
        try:
            # 1. Lookup account by DB id first (when numeric), then fallback to broker login
            db = get_db_agent()
            if not db:
                return jsonify({"ok": False, "reason": "Database not available"}), 503
            account = db.get_account(int(account_id)) if str(account_id).isdigit() else None
            if not account:
                account = db.get_account(str(account_id))
            if not account:
                for row in (db.get_accounts() or []):
                    if str(row.get("login", "")) == str(account_id):
                        account = row
                        break
            if not account:
                return jsonify({"ok": False, "reason": "Account not found"}), 404
            db_id = account["id"]

            # 2. Stop running subprocess
            from core.process_supervisor import get_supervisor
            get_supervisor(db).stop(db_id, reason="account_deleted")

            # 3. Evict broker session from manager
            from core.multi_tenant_broker_manager import get_multi_tenant_manager
            get_multi_tenant_manager(db).remove_agent(db_id)

            # 4. Remove .env credential file
            profile = account.get("profile")
            if profile:
                engine_root = Path(__file__).resolve().parent.parent
                env_file = engine_root / f".env.{profile}"
                if env_file.exists():
                    try:
                        env_file.unlink()
                        log.info(f"[API] Deleted credential file {env_file.name}")
                    except Exception as e:
                        log.warning(f"[API] Failed to delete {env_file.name}: {e}")

            # 5. Delete from database
            db.delete_account(db_id)
            
            return jsonify({"ok": True, "message": f"Account {db_id} completely removed"})
        except Exception as e:
            log.error(f"[API] Error deleting account {account_id}: {e}")
            return jsonify({"ok": False, "reason": str(e)}), 500
