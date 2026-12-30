"""
Persistence + live state for backtest jobs.

  Database/backtest_runs.db     history table (own SQLite file: never contends with crave.db)
  State/backtests/<job>/events.jsonl   append-only, numbered events  -> SSE tails this (resumable via ?since=seq)
  State/backtests/<job>/snapshot.json  full current state (atomic replace) -> polling fallback / page reload
  State/backtests/<job>/CANCEL         flag file checked by the runner
Only the runner process writes events/snapshot; the Flask server only reads them.
"""
import hashlib, json, os, sqlite3, threading, time, uuid
from datetime import datetime, timezone
from pathlib import Path
from . import settings as S
from . import PHASES

WEIGHTS = {"data": 15, "backtest": 15, "monte_carlo": 10, "wfo": 35, "sensitivity": 25}
TERMINAL = {"completed", "negative", "inconclusive", "failed", "cancelled"}

def now(): return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
def job_dir(job_id) -> Path:
    d = S.RUNS_DIR / job_id; d.mkdir(parents=True, exist_ok=True); return d

_SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs(
  id TEXT PRIMARY KEY, created_at TEXT, started_at TEXT, finished_at TEXT, strategy_ref TEXT, strategy_name TEXT,
  symbol TEXT, days INTEGER, status TEXT, verdict TEXT, phase_status TEXT, summary TEXT, params TEXT, error TEXT,
  pid INTEGER, lineage_id TEXT, council_status TEXT, provenance TEXT);
CREATE INDEX IF NOT EXISTS ix_jobs_created ON jobs(created_at DESC);
CREATE TABLE IF NOT EXISTS trials(
  id INTEGER PRIMARY KEY AUTOINCREMENT, created_at TEXT, job_id TEXT, lineage_id TEXT, strategy_ref TEXT,
  code_hash TEXT, params_hash TEXT, symbol TEXT, timeframe TEXT, data_hash TEXT, window_key TEXT, split TEXT,
  is_sharpe REAL, oos_sharpe REAL, expectancy_r REAL, trades INTEGER, sharpe REAL, returns_json TEXT);
CREATE INDEX IF NOT EXISTS ix_trials_lineage ON trials(lineage_id, created_at DESC);
CREATE TABLE IF NOT EXISTS holdout_evals(
  id INTEGER PRIMARY KEY AUTOINCREMENT, created_at TEXT, job_id TEXT, lineage_id TEXT, strategy_ref TEXT,
  code_hash TEXT, holdout_hash TEXT, symbol TEXT, timeframe TEXT, start_ts TEXT, end_ts TEXT,
  eval_index INTEGER, metrics_json TEXT);
CREATE INDEX IF NOT EXISTS ix_holdout_key ON holdout_evals(lineage_id, holdout_hash);
CREATE TABLE IF NOT EXISTS holdout_registry(
  symbol TEXT, timeframe TEXT, holdout_start TEXT, holdout_end TEXT, created_at TEXT, job_id TEXT,
  PRIMARY KEY(symbol, timeframe));
CREATE TABLE IF NOT EXISTS holdout_probes(
  id INTEGER PRIMARY KEY AUTOINCREMENT, created_at TEXT, job_id TEXT, lineage_id TEXT,
  holdout_hash TEXT, symbol TEXT, timeframe TEXT, trades INTEGER);
CREATE INDEX IF NOT EXISTS ix_holdout_probes_key ON holdout_probes(lineage_id, holdout_hash);
"""
_lock = threading.RLock()
class _Conn(sqlite3.Connection):
    """`with conn() as c:` must commit/rollback AND close (plain sqlite3 only commits -> leaked handles)."""
    def __exit__(self, *exc):
        try:
            return super().__exit__(*exc)
        finally:
            self.close()

_schema_ready = set()
def conn():
    db_path = Path(S.DB_PATH)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(str(db_path), timeout=15, check_same_thread=False, factory=_Conn)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA busy_timeout=15000")
    key = str(db_path.resolve())
    need_init = key not in _schema_ready
    if not need_init:
        try:
            tables = {
                r[0]
                for r in c.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name IN ('jobs','holdout_probes')"
                ).fetchall()
            }
            if not {"jobs", "holdout_probes"}.issubset(tables):
                need_init = True
        except Exception:
            need_init = True
    if need_init:                 # schema/migrations on first use or after DB recreation
        with _lock:
            _schema_ready.discard(key)
            try:
                c.execute("PRAGMA journal_mode=WAL")
                c.executescript(_SCHEMA)
                cols = {r[1] for r in c.execute("PRAGMA table_info(jobs)").fetchall()}
                if "provenance" not in cols:
                    c.execute("ALTER TABLE jobs ADD COLUMN provenance TEXT")
                _schema_ready.add(key)
            except Exception:
                c.close()
                raise
    return c

def create_job(strategy_ref, symbol, days, params=None, name=None, lineage_id=None) -> str:
    jid = "bt_" + datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S") + "_" + uuid.uuid4().hex[:8]
    ps = {p: "pending" for p in PHASES}
    with _lock, conn() as c:
        c.execute("INSERT INTO jobs(id,created_at,strategy_ref,strategy_name,symbol,days,status,phase_status,params,lineage_id,council_status) "
                  "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                  (jid, now(), strategy_ref, name or strategy_ref, symbol, days, "queued", json.dumps(ps),
                   json.dumps(params or {}), lineage_id or strategy_ref, "not_needed"))
    job_dir(jid); return jid

def update_job(jid, **cols):
    if not cols:
        return
    for k in ("phase_status", "summary", "params", "provenance"):
        if k in cols and not isinstance(cols[k], str): cols[k] = json.dumps(cols[k], default=str)
    with _lock, conn() as c:
        c.execute(f"UPDATE jobs SET {', '.join(k + '=?' for k in cols)} WHERE id=?", (*cols.values(), jid))

def get_job(jid):
    with conn() as c:
        r = c.execute("SELECT * FROM jobs WHERE id=?", (jid,)).fetchone()
    return _row(r) if r else None

def list_jobs(limit=S.HISTORY_LIMIT):
    with conn() as c:
        rows = c.execute("SELECT * FROM jobs ORDER BY created_at DESC, id DESC LIMIT ?", (limit,)).fetchall()
    return [_row(r) for r in rows]

def claim_job(jid) -> bool:
    """Atomically move queued -> running iff NO other job is running. Safe across processes (bot + server managers)."""
    with _lock, conn() as c:
        cur = c.execute("UPDATE jobs SET status='running', started_at=? WHERE id=? AND status='queued' "
                        "AND NOT EXISTS (SELECT 1 FROM jobs WHERE status='running')", (now(), jid))
        return cur.rowcount == 1

def job_age_s(j) -> float:
    """Seconds since the runner last proved it is alive (heartbeat, else since it was claimed)."""
    hb = heartbeat_age(j["id"])
    if hb < 1e8: return hb
    try: return time.time() - datetime.strptime(j["started_at"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()
    except Exception: return 1e9

def lineage_count(lineage_id) -> int:
    with conn() as c:
        return c.execute("SELECT COUNT(*) FROM jobs WHERE lineage_id=? AND status IN ('completed','negative','inconclusive')",
                         (lineage_id,)).fetchone()[0]

def _row(r):
    d = dict(r)
    for k in ("phase_status", "summary", "params", "provenance"):
        try: d[k] = json.loads(d[k]) if d.get(k) else {}
        except Exception: d[k] = {}
    return d

def _hash_obj(obj) -> str:
    return hashlib.sha256(json.dumps(obj, sort_keys=True, default=str).encode("utf-8")).hexdigest()[:16]

def record_trial(*, job_id="", lineage_id="", strategy_ref="", code_hash="", params=None,
                 symbol="", timeframe="15m", data_hash="", window_key="full", split="full",
                 is_sharpe=None, oos_sharpe=None, expectancy_r=None, trades=0, sharpe=None,
                 returns=None):
    """Append an evaluated configuration into the cumulative trial registry for DSR/PBO."""
    ph = _hash_obj(params or {})
    rjson = json.dumps([round(float(x), 5) for x in returns], separators=(",", ":")) if returns is not None else None
    with _lock, conn() as c:
        c.execute(
            "INSERT INTO trials(created_at,job_id,lineage_id,strategy_ref,code_hash,params_hash,"
            "symbol,timeframe,data_hash,window_key,split,is_sharpe,oos_sharpe,expectancy_r,trades,sharpe,returns_json) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (now(), str(job_id), str(lineage_id or strategy_ref), str(strategy_ref), str(code_hash), ph,
             str(symbol), str(timeframe), str(data_hash), str(window_key), str(split),
             None if is_sharpe is None else float(is_sharpe),
             None if oos_sharpe is None else float(oos_sharpe),
             None if expectancy_r is None else float(expectancy_r),
             int(trades or 0), None if sharpe is None else float(sharpe), rjson),
        )

def get_lineage_trials(lineage_id: str, limit: int = None) -> list[dict]:
    sql = (
        "SELECT id, created_at, job_id, lineage_id, strategy_ref, code_hash, params_hash,"
        " symbol, timeframe, data_hash, window_key, split, is_sharpe, oos_sharpe,"
        " expectancy_r, trades, sharpe, returns_json "
        "FROM ("
        "  SELECT *, ROW_NUMBER() OVER ("
        "    PARTITION BY COALESCE(code_hash, ''), COALESCE(params_hash, ''), COALESCE(symbol, ''), COALESCE(timeframe, '')"
        "    ORDER BY COALESCE(trades, 0) DESC, id DESC"
        "  ) AS _rn "
        "  FROM trials WHERE lineage_id=?"
        ") WHERE _rn = 1 ORDER BY id DESC"
    )
    params = [str(lineage_id)]
    if limit is not None:
        sql += " LIMIT ?"
        params.append(int(limit))
    with conn() as c:
        rows = c.execute(sql, tuple(params)).fetchall()
    return [dict(r) for r in rows]

def count_trials(lineage_id: str = None) -> int:
    with conn() as c:
        if lineage_id:
            return int(c.execute("SELECT COUNT(*) FROM trials WHERE lineage_id=?", (str(lineage_id),)).fetchone()[0])
        return int(c.execute("SELECT COUNT(*) FROM trials").fetchone()[0])

def count_holdout_evals(lineage_id: str, holdout_hash: str) -> int:
    with conn() as c:
        return int(c.execute(
            "SELECT COUNT(*) FROM holdout_evals WHERE lineage_id=? AND holdout_hash=?",
            (str(lineage_id), str(holdout_hash)),
        ).fetchone()[0])

def record_holdout_eval(*, job_id: str, lineage_id: str, strategy_ref: str, code_hash: str,
                        holdout_hash: str, symbol: str, timeframe: str, start_ts: str, end_ts: str,
                        metrics: dict) -> int:
    """Append an evaluation of the protected final holdout slice and return 1-based peek count."""
    with _lock, conn() as c:
        prev = int(c.execute(
            "SELECT COUNT(*) FROM holdout_evals WHERE lineage_id=? AND holdout_hash=?",
            (str(lineage_id), str(holdout_hash)),
        ).fetchone()[0])
        eval_idx = prev + 1
        c.execute(
            "INSERT INTO holdout_evals(created_at,job_id,lineage_id,strategy_ref,code_hash,holdout_hash,"
            "symbol,timeframe,start_ts,end_ts,eval_index,metrics_json) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (now(), str(job_id), str(lineage_id), str(strategy_ref), str(code_hash), str(holdout_hash),
             str(symbol), str(timeframe), str(start_ts), str(end_ts), eval_idx, json.dumps(metrics or {}, default=str)),
        )
        return eval_idx

def get_frozen_holdout(symbol: str, timeframe: str):
    with conn() as c:
        r = c.execute("SELECT holdout_start, holdout_end, created_at FROM holdout_registry WHERE symbol=? AND timeframe=?",
                      (str(symbol), str(timeframe))).fetchone()
    return dict(r) if r else None

def freeze_holdout(symbol: str, timeframe: str, holdout_start: str, holdout_end: str, job_id: str = "") -> dict:
    """First writer wins: the first run for (symbol, timeframe) defines the holdout for every lineage and every later run."""
    with _lock, conn() as c:
        c.execute("INSERT OR IGNORE INTO holdout_registry(symbol,timeframe,holdout_start,holdout_end,created_at,job_id) VALUES(?,?,?,?,?,?)",
                  (str(symbol), str(timeframe), str(holdout_start), str(holdout_end), now(), str(job_id)))
        r = c.execute("SELECT holdout_start, holdout_end, created_at FROM holdout_registry WHERE symbol=? AND timeframe=?",
                      (str(symbol), str(timeframe))).fetchone()
    return dict(r)

def count_holdout_peeks_global(symbol: str, timeframe: str, holdout_hash: str) -> int:
    """Peeks at this holdout across ALL lineages (every strategy that looked at it adds multiplicity)."""
    with conn() as c:
        return int(c.execute("SELECT COUNT(*) FROM holdout_evals WHERE symbol=? AND timeframe=? AND holdout_hash=?",
                             (str(symbol), str(timeframe), str(holdout_hash))).fetchone()[0])

def count_holdout_probes(lineage_id: str, holdout_hash: str) -> int:
    """Count prior inconclusive sub-threshold holdout probes for (lineage_id, holdout_hash)."""
    with conn() as c:
        return int(c.execute(
            "SELECT COUNT(*) FROM holdout_probes WHERE lineage_id=? AND holdout_hash=?",
            (str(lineage_id), str(holdout_hash)),
        ).fetchone()[0])

def record_holdout_probe(*, job_id: str, lineage_id: str, holdout_hash: str,
                         symbol: str, timeframe: str, trades: int) -> int:
    """Record a sub-threshold inconclusive holdout probe and return updated count."""
    with _lock, conn() as c:
        c.execute(
            "INSERT INTO holdout_probes(created_at,job_id,lineage_id,holdout_hash,symbol,timeframe,trades) "
            "VALUES(?,?,?,?,?,?,?)",
            (now(), str(job_id), str(lineage_id), str(holdout_hash), str(symbol), str(timeframe), int(trades or 0)),
        )
        return int(c.execute(
            "SELECT COUNT(*) FROM holdout_probes WHERE lineage_id=? AND holdout_hash=?",
            (str(lineage_id), str(holdout_hash)),
        ).fetchone()[0])

def delete_job(jid: str) -> dict:
    """Delete a non-running backtest job from SQLite (jobs/trials/holdout_evals) and State/backtests/<jid>."""
    import shutil
    j = get_job(jid)
    if not j:
        return {"ok": False, "code": 404, "error": "not found"}
    if j.get("status") in ("running", "queued"):
        return {"ok": False, "code": 409, "error": "Cannot delete an active or queued backtest; cancel it first."}
    with _lock, conn() as c:
        c.execute("DELETE FROM trials WHERE job_id=?", (jid,))
        c.execute("DELETE FROM holdout_evals WHERE job_id=?", (jid,))
        c.execute("DELETE FROM jobs WHERE id=?", (jid,))
    jdir = S.RUNS_DIR / jid
    if jdir.exists():
        shutil.rmtree(jdir, ignore_errors=True)
    return {"ok": True, "deleted_id": jid}

# ── live state ───────────────────────────────────────────────────────────────
class JobState:
    def __init__(self, jid, meta):
        self.jid = jid; self.dir = job_dir(jid); self._t_ev = {}; self._t_snap = 0.0
        self._ev_lock = threading.Lock()
        ev_path = self.dir / "events.jsonl"
        last_seq = 0
        if ev_path.exists():
            try:
                for ln in ev_path.read_text(encoding="utf-8", errors="ignore").splitlines():
                    if not ln.strip():
                        continue
                    try:
                        last_seq = max(last_seq, int(json.loads(ln).get("seq") or 0))
                    except Exception:
                        last_seq += 1
            except Exception:
                pass
        self.seq = last_seq
        self.snap = {"job_id": jid, "status": "running", "created_at": meta.get("created_at"), "started_at": now(),
                     "finished_at": None, "updated_at": now(), "current_phase": None, "overall_progress": 0.0,
                     "strategy_ref": meta["strategy_ref"], "strategy_name": meta["strategy_name"], "symbol": meta["symbol"],
                     "days": meta["days"], "phases": {p: {"status": "pending", "progress": 0.0, "message": "", "checks": [],
                                                           "metrics": {}, "started_at": None, "finished_at": None} for p in PHASES},
                     "live": {"trades": 0, "cum_r": 0.0, "progress": 0.0}, "metrics": None, "verdict": None,
                     "verdict_detail": None, "council": {"status": "not_needed"}, "log": [], "error": None, "pid": os.getpid()}
        self.events = open(ev_path, "a", encoding="utf-8", buffering=1)
        self._alive = True
        threading.Thread(target=self._beat, daemon=True).start()
        self.flush(force=True)

    def _beat(self):
        hb = self.dir / "heartbeat"
        while self._alive:
            try: hb.write_text(str(time.time()))
            except Exception: pass
            time.sleep(4)

    def emit(self, type_, throttle=0.0, **data):
        with self._ev_lock:
            t = time.time()
            if throttle and t - self._t_ev.get(type_, 0) < throttle: return
            self._t_ev[type_] = t; self.seq += 1
            self.events.write(json.dumps({"seq": self.seq, "ts": now(), "type": type_, "data": data}, default=str) + "\n")

    def flush(self, force=False):
        with self._ev_lock:
            t = time.time()
            if not force and t - self._t_snap < 0.5: return
            self._t_snap = t; self.snap["updated_at"] = now()
            p = self.dir / "snapshot.json"; tmp = p.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.snap, default=str), encoding="utf-8")
            # Windows antivirus / file-lock can block os.replace on first write.
            # Retry up to 5 times with exponential back-off before giving up.
            for _attempt in range(5):
                try:
                    os.replace(tmp, p); break
                except PermissionError:
                    if _attempt == 4: raise
                    time.sleep(0.1 * (2 ** _attempt))   # 0.1s, 0.2s, 0.4s, 0.8s

    def _overall(self):
        tot = 0.0
        for p, w in WEIGHTS.items():
            ph = self.snap["phases"][p]
            tot += w * (1.0 if ph["status"] in ("pass", "fail", "inconclusive", "skipped", "done") else ph["progress"])
        self.snap["overall_progress"] = round(tot, 1)

    def log(self, msg, level="info"):
        self.snap["log"] = (self.snap["log"] + [{"t": now(), "level": level, "msg": msg}])[-60:]
        self.emit("log", level=level, msg=msg); self.flush()

    def phase_start(self, p, message=""):
        ph = self.snap["phases"][p]; ph.update(status="running", progress=0.0, message=message, started_at=now())
        self.snap["current_phase"] = p; self._overall()
        self.emit("phase_start", phase=p, message=message); self.flush(True); self.sync_db()

    def phase_progress(self, p, frac, message="", **extra):
        ph = self.snap["phases"][p]; ph["progress"] = round(max(0.0, min(1.0, frac)), 3)
        if message: ph["message"] = message
        ph.update({k: v for k, v in extra.items() if v is not None}); self._overall()
        self.emit("phase_progress", throttle=0.25, phase=p, progress=ph["progress"], message=ph["message"], **extra)
        self.flush()

    def phase_done(self, p, status, **result):
        ph = self.snap["phases"][p]
        ph.update(status=status, progress=1.0, finished_at=now(), **result); self._overall()
        self.emit("phase_done", phase=p, status=status, checks=result.get("checks", []), metrics=result.get("metrics", {}))
        self.flush(True); self.sync_db()

    def set_live(self, **kv):
        self.snap["live"].update(kv); self.emit("live", throttle=0.4, **self.snap["live"]); self.flush()

    def sync_db(self):
        update_job(self.jid, phase_status={p: v["status"] for p, v in self.snap["phases"].items()})

    def finish(self, status, verdict, detail, summary=None, error=None):
        self.snap.update(status=status, verdict=verdict, verdict_detail=detail, finished_at=now(), error=error,
                         current_phase=None, metrics=summary)
        self.snap["overall_progress"] = 100.0 if status in ("completed", "negative", "inconclusive") else self.snap["overall_progress"]
        self.emit("finished", status=status, verdict=verdict, detail=detail); self.flush(True)
        update_job(self.jid, status=status, verdict=verdict, finished_at=now(), summary=summary or {}, error=error,
                   phase_status={p: v["status"] for p, v in self.snap["phases"].items()})

    def close(self):
        self._alive = False
        try: self.events.close()
        except Exception: pass

class Cancelled(RuntimeError): ...
def cancel_requested(jid) -> bool: return (job_dir(jid) / "CANCEL").exists()
def request_cancel(jid): (job_dir(jid) / "CANCEL").write_text(now())
def heartbeat_age(jid) -> float:
    try: return time.time() - float((S.RUNS_DIR / jid / "heartbeat").read_text())
    except Exception: return 1e9

def read_snapshot(jid):
    p = S.RUNS_DIR / jid / "snapshot.json"
    try: return json.loads(p.read_text(encoding="utf-8"))
    except Exception: return None
