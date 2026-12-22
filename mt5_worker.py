"""GitHub Actions execution worker for MT5 Bridge.

Claims queued jobs from the Vercel control plane, executes them on a warm
MetaTrader 5 terminal, posts results, and keeps account snapshots fresh.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
import traceback
from typing import Any, Dict, Optional

import requests

from mt5_pool import Mt5Error, TerminalPool, WATCHLIST
from bot_logic import decide as bot_decide, decide_bot2, decide_model, MODELS
from datetime import datetime, timezone

API = (os.environ.get("MT5_API_URL") or "").rstrip("/")
SECRET = os.environ.get("MT5_WORKER_SECRET") or ""
WORKER_ID = os.environ.get("MT5_WORKER_ID") or "github-%s" % os.environ.get("GITHUB_RUN_ID", "local")
SHARD = int(os.environ.get("MT5_SHARD", "0"))
SHARDS = int(os.environ.get("MT5_SHARDS", "1"))
DURATION = int(os.environ.get("MT5_DURATION_SECONDS", "20700"))
POLL = float(os.environ.get("MT5_POLL_SECONDS", "5"))
SNAPSHOT_INTERVAL = float(os.environ.get("MT5_SNAPSHOT_SECONDS", "1"))
DRY_RUN = os.environ.get("MT5_DRY_RUN") == "1"

HEADERS = {"X-Worker-Secret": SECRET, "Content-Type": "application/json", "User-Agent": "mt5-bridge-worker/1.3.2"}
WAKE = threading.Event()
STOP = threading.Event()
ACTIVE: Dict[str, Dict[str, Any]] = {}
ACTIVE_LOCK = threading.Lock()
POOL_LOCK = threading.RLock()


def log(message: str) -> None:
    print("[mt5-worker] %s" % message, flush=True)


def api(path: str, method: str = "POST", body: Optional[Dict[str, Any]] = None, timeout: int = 60) -> Dict[str, Any]:
    if not API or not SECRET:
        raise RuntimeError("MT5_API_URL and MT5_WORKER_SECRET are required")
    res = requests.request(
        method,
        API + path,
        headers=HEADERS,
        json=body if body is not None else {},
        timeout=timeout,
    )
    if res.status_code >= 400:
        raise RuntimeError("API %s -> %s %s" % (path, res.status_code, res.text[:300]))
    if not res.text:
        return {}
    return res.json()


def claim() -> Optional[Dict[str, Any]]:
    payload = api("/v1/worker/claim", body={"workerId": WORKER_ID, "shard": SHARD, "shards": SHARDS})
    job = payload.get("job")
    if not job:
        return None
    return payload


def execute(pool: TerminalPool, job: Dict[str, Any], creds: Dict[str, Any]) -> Any:
    op = job.get("op")
    payload = job.get("payload") or {}
    if op == "snapshot":
        return pool.snapshot(creds)
    if op == "connect":
        return pool.connect(creds)
    if op == "info":
        return pool.account(creds)
    if op == "positions":
        return {"positions": pool.positions(creds)}
    if op == "open_position":
        return pool.open_position(creds, payload)
    if op == "close_position":
        return pool.close_position(creds, payload)
    if op == "modify_position":
        return pool.modify_position(creds, payload)
    if op == "orders":
        return {"orders": pool.orders(creds)}
    if op == "place_order":
        return pool.place_order(creds, payload)
    if op == "cancel_order":
        return pool.cancel_order(creds, payload)
    if op == "history":
        return pool.history(creds, payload)
    if op == "symbols":
        return pool.symbols(creds, payload)
    if op == "prices":
        raw = payload.get("symbols") or ""
        symbols = [s.strip() for s in str(raw).split(",") if s.strip()] or WATCHLIST
        return pool.prices(creds, symbols)
    if op == "status":
        return pool.status(creds)
    if op == "close_all":
        return pool.close_all(creds)
    raise Mt5Error("Unsupported op: %s" % op, "unsupported_op")


def push_snapshot(pool: TerminalPool, account_id: str, creds: Dict[str, Any]) -> None:
    try:
        with POOL_LOCK:
            snap = pool.snapshot(creds)
        api("/v1/worker/snapshot", body={"accountId": account_id, "snapshot": snap})
    except Exception as e:
        log("snapshot failed for %s: %s" % (account_id, e))


def process(pool: TerminalPool, claimed: Dict[str, Any]) -> None:
    job = claimed.get("job") or {}
    creds = claimed.get("credentials") or {}
    job_id = job.get("id")
    account_id = job.get("accountId")
    op = job.get("op")
    started = time.time()
    try:
        if not creds:
            raise Mt5Error("Missing credentials for job", "credential_error")
        # Read-only queued jobs must never fight the bot loop for the
        # single terminal (account switching = IPC timeouts, bot starved
        # behind POOL_LOCK). Bot cycle + snapshot loop serve this data.
        if op in ("snapshot", "connect", "info", "positions", "prices", "status", "symbols", "history", "orders"):
            raise Mt5Error("Terminal reserved for bot execution; read job skipped", "terminal_busy")
        with POOL_LOCK:
            result = execute(pool, job, creds)
        if op == "snapshot":
            api("/v1/worker/snapshot", body={"accountId": account_id, "snapshot": result})
            result = {"saved": True}
        api(
            "/v1/worker/result",
            body={"jobId": job_id, "status": "completed", "result": result},
        )
        with ACTIVE_LOCK:
            ACTIVE[account_id] = creds
        log("job %s %s completed in %.1fs" % (job_id, op, time.time() - started))
        if op not in ("snapshot", "prices", "symbols", "history", "status"):
            push_snapshot(pool, account_id, creds)
    except Exception as e:
        code = getattr(e, "code", "worker_error")
        details = getattr(e, "details", None)
        log("job %s %s failed: %s" % (job_id, op, e))
        try:
            api(
                "/v1/worker/result",
                body={
                    "jobId": job_id,
                    "status": "failed",
                    "error": {"code": code, "message": str(e), "details": details},
                },
            )
        except Exception as post_error:
            log("failed to post job error: %s" % post_error)


BOT_MAGIC = 770001
BOT2_MAGIC = 770002
BOT_MAGICS = {k:v["magic"] for k,v in MODELS.items()}
BOT_TIMEFRAMES = {"bot1":"M15","bot2":"M5","axiom":"M5","m27":"M15","lightning":"H1","rr13":"M15","cross106":"M15"}
BOT_DISPLAY = {"bot1":"BOT 1","bot2":"BOT 2","axiom":"Axiom","m27":"M27","lightning":"Lightning","rr13":"1:3 RR","cross106":"106 v2"}

def trade_comment(model):
    return "Gujje FX \U0001f4aa\U0001f3fe..%s" % BOT_DISPLAY.get(str(model or "").lower(), str(model or "BOT"))
BOT_CYCLE_COUNT = 0
# Parent->heartbeat-child status file: the heartbeat child process cannot
# see ACTIVE/BOT_CYCLE_COUNT in the parent, and a bare heartbeat only
# proved the child was alive while the main bot loop could be hung in
# MT5 IPC. The parent publishes cycle/deadline/account status here; the
# child reports ready=false once the last cycle start/finish is stale.
import re as _re, tempfile as _tempfile
STATUS_FILE = os.environ.get("MT5_STATUS_FILE") or os.path.join(
    _tempfile.gettempdir(), "mt5-worker-%s.json" % _re.sub(r"[^A-Za-z0-9_-]", "_", WORKER_ID))
CYCLE_STALE_SECONDS = float(os.environ.get("MT5_CYCLE_STALE_SECONDS", "300"))
CHAIN_LEAD_SECONDS = float(os.environ.get("MT5_CHAIN_LEAD_SECONDS", "900"))
_STATUS = {"phase": "booting", "ready": False}
DEADLINE_TS = None
_CHAIN_REQUESTED = False

def _write_status(**kw):
    _STATUS.update(kw)
    try:
        tmp = STATUS_FILE + ".tmp"
        with open(tmp, "w") as f:
            json.dump(_STATUS, f)
        os.replace(tmp, STATUS_FILE)
    except Exception:
        pass

def _read_status():
    try:
        with open(STATUS_FILE) as f:
            return json.load(f)
    except Exception:
        return {}

def _request_chain(deadline_ts):
    """Ask the bridge (worker-auth) to dispatch the successor generation
    ~CHAIN_LEAD_SECONDS before this worker ends, so it is already queued
    behind the per-shard concurrency group when this job finishes. This
    must not rely on a post-job workflow step, which a job timeout/cancel
    can skip. Server debounces, so every shard may ask."""
    global _CHAIN_REQUESTED
    if _CHAIN_REQUESTED or deadline_ts is None:
        return
    remaining = deadline_ts - time.time()
    if remaining > CHAIN_LEAD_SECONDS or remaining < 30:
        return
    try:
        row = api("/v1/worker/chain-request",
                  body={"workerId": WORKER_ID, "shard": SHARD, "shards": SHARDS,
                        "deadlineAt": datetime.fromtimestamp(deadline_ts, timezone.utc).isoformat()},
                  timeout=20)
        log("chain successor requested remaining=%.0fs result=%s" % (remaining, row))
        _CHAIN_REQUESTED = True
        _write_status(chainRequestedAt=_iso_now(), chainResult=row)
    except Exception as e:
        log("chain request failed (will retry next cycle): %s" % str(e)[:160])

_BOT_CACHE = {}  # account_id -> (ts, hist, closes)
WORKER_VERSION = "1.3.2"
IDLE_BALANCE_MAX_AGE_SECONDS = 45.0
# An idle refresh that needs a terminal switch (kill + re-login on the
# single terminal) can take minutes on a bad broker route, so it must
# never alternate between two idle accounts every cycle: that starved
# whole 2-account shards (cycle age > CYCLE_STALE_SECONDS, ready=false
# sustained, and an enabled bot / Start ack on the shard would wait
# behind the switch). Switch-required idle refreshes run at most this
# often per account; the last good balance stays visible meanwhile.
IDLE_BALANCE_SWITCH_MAX_AGE_SECONDS = float(
    os.environ.get("MT5_IDLE_BALANCE_SWITCH_SECONDS", "1800"))

def _iso_now():
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")

def _parse_iso(value):
    """Parse an ISO timestamp to epoch seconds; None if absent/unparseable."""
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)):
        return float(value)
    try:
        dt = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
    except Exception:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()

def _balance_fields(acc):
    return {
        "balance": acc.get("balance"),
        "equity": acc.get("equity"),
        "freeMargin": acc.get("freeMargin"),
        "margin": acc.get("margin"),
        "marginLevel": acc.get("marginLevel"),
        "accountCurrency": acc.get("currency") or acc.get("accountCurrency"),
        "balanceAsOf": _iso_now(),
        "balanceError": None,
    }

def _fetch_balance(pool, creds, fast=False):
    """Fetch account balance on the SAME terminal/identity as trading.

    pool.account() goes through pool._ensure(), which reconnects and
    strictly verifies login+server, so the balance can never be read from
    another account's terminal session. fast=True (idle switch only)
    bounds the connect attempts; identity verification is unchanged.
    Returns (fields, error): on success fields is the full balance set;
    on failure fields only carries balanceError so callers merge it over
    (preserving) the last good balance instead of blanking it.
    """
    try:
        with POOL_LOCK:
            acc = pool.account(creds, fast=fast) or {}
        if not isinstance(acc, dict) or acc.get("balance") is None:
            raise RuntimeError("account balance unavailable")
        # Belt-and-braces identity check on top of pool._ensure().
        if acc.get("login") is not None and creds.get("login") is not None \
                and str(acc.get("login")) != str(creds.get("login")):
            raise RuntimeError("account identity mismatch on balance read; balance blocked")
        if acc.get("server") and creds.get("server") \
                and str(acc.get("server")).strip().lower() != str(creds.get("server")).strip().lower():
            raise RuntimeError("account identity mismatch on balance read; balance blocked")
        return _balance_fields(acc), None
    except Exception as e:
        return {"balanceError": str(e)[:300]}, str(e)[:300]

def _model_of(cfg):
    """(model, known): missing/empty defaults to bot1; anything else must
    be a known model or it is reported unknown (never BOT 1 fallback)."""
    raw = cfg.get("botModel")
    if raw is None or str(raw).strip() == "":
        return "bot1", True
    model = str(raw).strip().lower()
    return model, model in BOT_MAGICS

def _pool_attached(pool, creds):
    """Scheduling hint only: is the single terminal already on this
    account? pool.current is never identity proof — pool._ensure()
    still strictly verifies actual login+server before any read."""
    cur = getattr(pool, "current", None) or {}
    if not cur.get("login") or not creds.get("login"):
        return False
    return (str(cur.get("login")) == str(creds.get("login"))
            and str(cur.get("server") or "").strip().lower()
            == str(creds.get("server") or "").strip().lower())

def _idle_balance_decision(state, attached, has_active, now_ts=None):
    """(due, reason) for an idle balance-only refresh.

    - Any enabled/command row on the shard: never refresh idle. The
      terminal belongs to the active account; switching away (and back
      next cycle) can stall trading / the Start ack for minutes. An
      explicit request is deferred, not dropped: the caller leaves
      balanceRefreshRequestedAt untouched, so it is served once no
      active row remains. Last good balance stays visible meanwhile.
    - Explicit request (no active row): due, even if a switch is needed.
    - Already attached: due when stale (>45s); this is a cheap
      identity-checked read with no switch.
    - Switch required: due only when never attempted (first balance)
      or the last good balance / attempt is older than
      IDLE_BALANCE_SWITCH_MAX_AGE_SECONDS, so two idle accounts cannot
      alternate-switch every cycle and starve the shard.
    """
    if has_active:
        return False, "deferred_active_account_on_shard"
    if state.get("balanceRefreshRequestedAt"):
        return True, "explicit_request"
    now_ts = time.time() if now_ts is None else now_ts
    stamps = [t for t in (_parse_iso(state.get("balanceAsOf")),
                          _parse_iso(state.get("balanceRefreshAttemptedAt"))) if t is not None]
    if attached:
        if not stamps:
            return True, "attached_no_balance_yet"
        return ((now_ts - max(stamps)) > IDLE_BALANCE_MAX_AGE_SECONDS,
                "attached_stale")
    if not stamps:
        return True, "switch_first_balance"
    return ((now_ts - max(stamps)) > IDLE_BALANCE_SWITCH_MAX_AGE_SECONDS,
            "switch_stale")

def _idle_balance_due(state, now_ts=None):
    """Back-compat wrapper: attached-account staleness only. bot_cycle
    uses _idle_balance_decision(), which also gates terminal switches
    and shards with an enabled/command account."""
    return _idle_balance_decision(state, attached=True, has_active=False,
                                  now_ts=now_ts)[0]

def bot_cycle(pool: TerminalPool) -> None:
    global BOT_CYCLE_COUNT
    BOT_CYCLE_COUNT += 1
    _write_status(phase="cycling", botCycleCount=BOT_CYCLE_COUNT,
                  botCycleStartedAt=_iso_now())
    try:
        rows = api("/v1/worker/bot/accounts", body={"shard": SHARD, "shards": SHARDS, "workerId": WORKER_ID, "workerVersion": WORKER_VERSION}, timeout=30).get("accounts") or []
    except Exception as e:
        log("bot accounts failed: %s" % e)
        _write_status(ready=False, lastAccountsError=str(e)[:200],
                      botCycleFinishedAt=_iso_now())
        return
    _enabled_seen = sum(1 for r in rows if (r.get("config") or {}).get("enabled")
                        or (r.get("config") or {}).get("command"))
    _write_status(ready=True, lastAccountsOkAt=_iso_now(), lastAccountsError=None,
                  accountsSeen=len(rows), enabledSeen=_enabled_seen,
                  accounts=[r.get("accountId") for r in rows if r.get("accountId")])
    # workerAccounts returns ALL connected accounts: enabled/command rows
    # run the full bot cycle first; idle rows get at most one
    # balance-only refresh per cycle, and only under
    # _idle_balance_decision() gating (never switch away from an active
    # account; switch-required refreshes throttled) so they cannot
    # starve trading or the shard itself.
    def _row_key(r):
        c = r.get("config") or {}; s = r.get("state") or {}
        if c.get("enabled") or c.get("command"):
            return (0, 0, 0.0)
        return (1, 0 if s.get("balanceRefreshRequestedAt") else 1,
                _parse_iso(s.get("balanceAsOf")) or 0.0)
    rows = sorted(rows, key=_row_key)
    seen = set()
    idle_refreshed = False
    idle_deferred = 0
    has_active = _enabled_seen > 0
    for row in rows:
        cfg = row.get("config") or {}; account_id = row.get("accountId"); state = row.get("state") or {}
        creds = row.get("credentials") or {}
        if not account_id or account_id in seen: continue
        seen.add(account_id)
        balance_fields = {}
        bot_model, model_known = _model_of(cfg)
        try:
            if not cfg.get("enabled") and not cfg.get("command"):
                # Idle: balance-only refresh, gated so it can never
                # switch the terminal away from an enabled/command
                # account or alternate-switch between idle accounts
                # every cycle (see _idle_balance_decision). A deferred
                # explicit request stays pending in state, untouched.
                attached = _pool_attached(pool, creds)
                due, _due_reason = _idle_balance_decision(
                    state, attached=attached, has_active=has_active)
                if idle_refreshed or not due:
                    if not due and state.get("balanceRefreshRequestedAt"):
                        idle_deferred += 1
                    continue
                idle_refreshed = True
                balance_fields, bal_err = _fetch_balance(
                    pool, creds, fast=not attached)
                new_state = dict(state)
                new_state.pop("disableBot", None); new_state.pop("commandAck", None)
                new_state.update(balance_fields)
                if new_state.get("accountCurrency") is None and state.get("accountCurrency"):
                    new_state["accountCurrency"] = state["accountCurrency"]
                new_state.update({
                    "status": "stopped" if model_known else "blocked",
                    "blocked": not model_known,
                    "balanceRefreshRequestedAt": None,
                    "balanceRefreshAttemptedAt": _iso_now(),
                    "lastIdleBalanceAt": _iso_now(), "workerId": WORKER_ID,
                })
                if not model_known:
                    new_state.update({"reason": "unknown_bot_model", "botModel": bot_model,
                                      "error": "Unknown bot model '%s' — bot blocked, no orders opened." % bot_model})
                elif bal_err is None:
                    new_state["error"] = None
                try:
                    api("/v1/worker/bot/state", body={"accountId": account_id, "userId": row.get("userId"),
                        "state": new_state}, timeout=20)
                except Exception as e:
                    log("idle balance state post failed for %s: %s" % (account_id, str(e)[:160]))
                if bal_err is None:
                    with ACTIVE_LOCK: ACTIVE[account_id] = creds
                continue
            if not model_known:
                # Unknown model: never fall back to BOT 1, never open.
                # A close_basket command still closes positions matching
                # cfg.magic (the only magic we can trust for this model).
                try:
                    cfg_magic = int(cfg.get("magic")) if cfg.get("magic") else None
                except Exception:
                    cfg_magic = None
                balance_fields, bal_err = _fetch_balance(pool, creds)
                level = state.get("level", 0); profit = state.get("profit", 0)
                close_error = None
                if cfg_magic:
                    try:
                        with POOL_LOCK:
                            targets = [p for p in pool.positions(creds)
                                       if int(p.get("magic") or 0) == cfg_magic]
                            level = len(targets)
                            profit = round(sum(float(p.get("profit") or 0) + float(p.get("swap") or 0)
                                               for p in targets), 2)
                            if cfg.get("command") == "close_basket" and not DRY_RUN:
                                for p in targets:
                                    pool.close_position(creds, {"ticket": p["ticket"],
                                        "comment": trade_comment(bot_model)})
                                log("unknown-model close_basket closed %s positions magic=%s"
                                    % (len(targets), cfg_magic))
                    except Exception as e:
                        close_error = str(e)[:300]
                is_close = cfg.get("command") == "close_basket"
                new_state = dict(state)
                new_state.pop("disableBot", None); new_state.pop("commandAck", None)
                new_state.update(balance_fields)
                if new_state.get("accountCurrency") is None and state.get("accountCurrency"):
                    new_state["accountCurrency"] = state["accountCurrency"]
                new_state.update({
                    "status": "stopped" if (is_close and not close_error) else "blocked",
                    "blocked": True, "reason": "unknown_bot_model",
                    "botModel": bot_model, "magic": cfg_magic,
                    "error": close_error or ("Unknown bot model '%s' — bot blocked, no orders opened. "
                                             "Choose a supported model." % bot_model),
                    "lastAction": "close_basket" if is_close else "none",
                    "level": level, "profit": profit, "lastCycleAt": _iso_now(),
                    "balanceRefreshRequestedAt": None,
                    "balanceRefreshAttemptedAt": _iso_now(),
                    "verifiedLogin": "***" + str(creds.get("login"))[-3:],
                    "verifiedServer": creds.get("server"), "shard": SHARD,
                })
                if is_close and not close_error:
                    new_state["commandAck"] = "close_basket"; new_state["disableBot"] = True
                try:
                    api("/v1/worker/bot/state", body={"accountId": account_id, "userId": row.get("userId"),
                        "state": new_state}, timeout=20)
                except Exception as e:
                    log("blocked state post failed for %s: %s" % (account_id, str(e)[:160]))
                if bal_err is None:
                    with ACTIVE_LOCK: ACTIVE[account_id] = creds
                continue
            try:
                api("/v1/worker/bot/state", body={"accountId": account_id, "userId": row.get("userId"),
                    "state": dict(state, status="connecting", error=None, lastCycleAt=_iso_now(),
                                  configRunId=cfg.get("runId"), workerId=WORKER_ID, shard=SHARD,
                                  startAckAt=_iso_now(), startAckRunId=cfg.get("runId"))}, timeout=15)
            except Exception:
                pass
            opened_orders = []
            order_verify = None
            close_verify = None
            symbol_req = cfg.get("symbol") or "BTCUSDm"
            bot_magic = BOT_MAGICS[bot_model]
            with POOL_LOCK:
                # Balance every cycle, same terminal/identity as trading.
                balance_fields, bal_err = _fetch_balance(pool, creds)
                if bal_err:
                    log("balance fetch failed for %s: %s" % (account_id, bal_err[:160]))
                _pr = pool.prices(creds, [symbol_req]); pr = _pr.get("prices") or []
                if not pr:
                    _errs=_pr.get("errors") or []
                    raise RuntimeError(_errs[0].get("error") if _errs else "no tick for bot symbol %s" % symbol_req)
                broker_symbol = pr[0].get("brokerSymbol") or symbol_req
                price = (float(pr[0]["bid"]) + float(pr[0]["ask"])) / 2
                _scale = float(pr[0].get("currencyScale") or 1) or 1
                positions = []
                for pos in pool.positions(creds):
                    if int(pos.get("magic") or 0) != bot_magic: continue
                    if str(pos.get("symbol") or "").upper() != str(broker_symbol).upper(): continue
                    positions.append({"ticket": pos["ticket"], "type": pos.get("side"), "volume": pos.get("volume"),
                                      "priceOpen": pos.get("openPrice"), "stopLoss": pos.get("stopLoss"), "profit": (float(pos.get("profit") or 0) + float(pos.get("swap") or 0)) / _scale,
                                      "time": pos.get("ticket")})
                now = datetime.now(timezone.utc); day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
                # Session target/SL: from Start (enabledAt), no day reset.
                sess_start = day_start
                try:
                    if cfg.get("enabledAt"): sess_start = datetime.fromisoformat(str(cfg["enabledAt"]).replace("Z","+00:00"))
                except Exception: pass
                realized = 0.0; realized_today = 0.0
                _cached = _BOT_CACHE.get(account_id)
                if _cached and time.time() - _cached[0] < 30:
                    hist, closes = _cached[1], _cached[2]
                else:
                    hist = pool.history(creds, {"from": min(day_start,sess_start).isoformat(), "to": now.isoformat(), "magic": bot_magic, "limit": 500})
                    try:
                        closes = [float(r["close"]) for r in pool.rates(creds, symbol_req, BOT_TIMEFRAMES.get(bot_model,"M15"), 60)]
                    except Exception:
                        closes = []
                    _BOT_CACHE[account_id] = (time.time(), hist, closes)
                for d in hist.get("deals") or []:
                    if int(d.get("entry") or 0) != 0:
                        amt = (float(d.get("profit") or 0) + float(d.get("commission") or 0) + float(d.get("swap") or 0)) / _scale
                        realized_today += amt
                        try: dt = datetime.fromisoformat(str(d.get("closedAt")).replace("Z","+00:00")) if d.get("closedAt") else now
                        except Exception: dt = now
                        if dt >= sess_start: realized += amt
                last_closed_ticket = None; last_closed_profit = None
                for d in hist.get("deals") or []:
                    if int(d.get("entry") or 0) == 0: continue
                    if str(d.get("symbol") or "").upper() != str(broker_symbol).upper(): continue
                    last_closed_ticket = d.get("ticket")
                    last_closed_profit = (float(d.get("profit") or 0) + float(d.get("commission") or 0) + float(d.get("swap") or 0)) / _scale
                    break
                cfg2=dict(cfg); cfg2["_bid"]=float(pr[0]["bid"]); cfg2["_ask"]=float(pr[0]["ask"]); cfg2["_point"]=float(pr[0].get("point") or 0.01); cfg2["_digits"]=int(pr[0].get("digits") or 2); cfg2["_stopsLevel"]=int(pr[0].get("stopsLevel") or 0); cfg2["_freezeLevel"]=int(pr[0].get("freezeLevel") or 0); cfg2["_now"]=time.time()
                _cd=[]
                for d in reversed(hist.get("deals") or []):
                    if int(d.get("entry") or 0) not in (1,3): continue
                    if str(d.get("symbol") or "").upper() != str(broker_symbol).upper(): continue
                    try: _dt=datetime.fromisoformat(str(d.get("closedAt")).replace("Z","+00:00")) if d.get("closedAt") else None
                    except Exception: _dt=None
                    if _dt and _dt < sess_start: continue
                    _cd.append({"id":d.get("id"),"side":d.get("side"),"profit":(float(d.get("profit") or 0)+float(d.get("commission") or 0)+float(d.get("swap") or 0))/_scale})
                cfg2["_closedDeals"]=_cd
                if bot_model=="cross106" and not positions:
                    try:
                        cfg2["_freeMargin"]=float(balance_fields.get("freeMargin") or state.get("freeMargin") or 0)
                        cfg2["_marginPerLotBuy"]=pool.margin_calc(creds,broker_symbol,"buy",1.0,float(pr[0]["ask"]))
                        cfg2["_marginPerLotSell"]=pool.margin_calc(creds,broker_symbol,"sell",1.0,float(pr[0]["bid"]))
                    except Exception as _me: log("cross margin calc failed: %s" % str(_me)[:120])
                cfg2["sessionBaselineRealized"]=None; cfg2["_contractSize"]=((float(pr[0].get("tickValue") or 0)/float(pr[0].get("tickSize") or 0))/_scale) if pr[0].get("tickValue") and pr[0].get("tickSize") else (float(pr[0].get("contractSize") or 1)/_scale); cfg2["_volumeMin"]=pr[0].get("volumeMin"); cfg2["_volumeStep"]=pr[0].get("volumeStep"); cfg2["_volumeMax"]=pr[0].get("volumeMax"); cfg2["_currencyScale"]=_scale; cfg2["_lastClosedTicket"]=last_closed_ticket; cfg2["_lastClosedProfit"]=last_closed_profit; decision = decide_model(bot_model, positions, price, cfg2, state, realized, closes=closes)
                action = decision.get("action")
                if action != "close_basket" and not DRY_RUN:
                    for _m in (decision.get("modifyOrders") or []):
                        try: pool.modify_position(creds, {"ticket": _m["ticket"], "sl": _m["slPrice"]})
                        except Exception as e: log("bot SL modify failed: %s" % str(e)[:160])
                if action == "open" and not DRY_RUN:
                    _orders=decision.get("openOrders") or [{"side":decision["side"],"volume":decision["volume"],"slPrice":decision.get("slPrice"),"tpPrice":decision.get("tpPrice")}]
                    _pre_tickets = {p["ticket"] for p in positions}
                    for _o in _orders:
                        _res = pool.open_position(creds, {"symbol": broker_symbol, "side": _o["side"], "volume": _o["volume"],
                                                   "magic": bot_magic, "comment": trade_comment(bot_model),
                                                   "sl": _o.get("slPrice") or 0, "tp": _o.get("tpPrice") or 0})
                        _ord = (_res or {}).get("order") or {}
                        opened_orders.append({"side": _o["side"], "volume": _o["volume"],
                                              "ticket": _ord.get("ticket"), "deal": _ord.get("deal"), "comment": trade_comment(bot_model),
                                              "retcode": _ord.get("retcode")})
                        log("bot opened %s %s %s ticket=%s" % (_o["side"], _o["volume"], broker_symbol, _ord.get("ticket")))
                    # First-order verify: re-read positions on the same
                    # verified terminal. Never re-open on a verify miss
                    # (duplicate risk); record it and let the next
                    # positions-based cycle decide.
                    try:
                        _now_pos = [p for p in pool.positions(creds)
                                    if int(p.get("magic") or 0) == bot_magic
                                    and str(p.get("symbol") or "").upper() == str(broker_symbol).upper()]
                        _new_pos = [p for p in _now_pos if p.get("ticket") not in _pre_tickets]
                        _matched = 0
                        for _o in opened_orders:
                            if any(str(p.get("side") or "").lower() == str(_o["side"]).lower()
                                   and abs(float(p.get("volume") or 0) - float(_o["volume"])) < 1e-9
                                   for p in _new_pos):
                                _matched += 1
                        order_verify = {"ok": _matched >= len(opened_orders),
                                        "expected": len(opened_orders), "matched": _matched,
                                        "newTickets": [p.get("ticket") for p in _new_pos], "comments": [p.get("comment") for p in _new_pos],
                                        "at": _iso_now()}
                    except Exception as _ve:
                        order_verify = {"ok": None, "expected": len(opened_orders),
                                        "error": str(_ve)[:200], "at": _iso_now()}
                    if order_verify.get("ok") is not True:
                        log("ORDER VERIFY not confirmed account=%s verify=%s" % (account_id, order_verify))
                elif action == "close_basket" and not DRY_RUN:
                    _closing = [pos["ticket"] for pos in positions]
                    for pos in positions:
                        pool.close_position(creds, {"ticket": pos["ticket"], "comment": trade_comment(bot_model)})
                    try:
                        _left = [p.get("ticket") for p in pool.positions(creds)
                                 if p.get("ticket") in _closing]
                        close_verify = {"ok": not _left, "expected": len(_closing),
                                        "remainingTickets": _left, "at": _iso_now()}
                    except Exception as _ve:
                        close_verify = {"ok": None, "expected": len(_closing),
                                        "error": str(_ve)[:200], "at": _iso_now()}
                    log("bot closed basket %s positions reason=%s verify=%s" % (len(positions), decision.get("reason"), close_verify))
                elif decision.get("trailActive") and decision.get("trailSlPrice") and not DRY_RUN:
                    # Weighted basket SL: same price all positions, only move
                    # in profit direction and only if broker distance allows.
                    sl=float(decision["trailSlPrice"]); spread=float(pr[0].get("spread") or 0)
                    point=float(pr[0].get("point") or 0.01)
                    min_dist=max(spread*2.0, point*2.0, float(pr[0].get("stopsLevel") or 0)*point, float(pr[0].get("freezeLevel") or 0)*point)
                    is_buy=str(positions[0].get("type") or "buy").lower() in ("buy","0") if positions else True
                    exec_price=float(pr[0]["bid"] if is_buy else pr[0]["ask"])
                    dist=(exec_price-sl) if is_buy else (sl-exec_price)
                    if dist>=min_dist:
                        for pos in positions:
                            cur=float(pos.get("stopLoss") or 0)
                            improves=(cur==0 or sl>cur+point) if is_buy else (cur==0 or sl<cur-point)
                            if improves:
                                try: pool.modify_position(creds, {"ticket": pos["ticket"], "sl": sl})
                                except Exception as e: log("trail SL modify failed: %s" % str(e)[:160])
            new_state = dict(state); new_state.pop("disableBot",None); new_state.pop("commandAck",None)
            new_state.update({"status": "running" if cfg.get("enabled") else "stopped", "symbol": broker_symbol, "price": price,
                              "level": decision.get("level", len(positions)), "profit": decision.get("profit", 0),
                              "target": decision.get("target"), "reason": decision.get("reason"),
                              "realizedToday": round(realized_today, 2), "realizedSession": round(realized, 2), "lastAction": action, "side": decision.get("side"), "volume": decision.get("volume"),
                              "analysis": decision.get("analysis"), "dailyTarget": cfg.get("dailyTargetProfitUsd"), "gridStepUsd": decision.get("gridStepUsd"),
                              "botModel": bot_model, "magic": bot_magic, "verifiedLogin": "***"+str(creds.get("login"))[-3:], "verifiedServer": creds.get("server"), "shard": SHARD, "resolvedSymbol": broker_symbol, "requestedSymbol": symbol_req, "accountCurrency": pr[0].get("accountCurrency"), "isCent": pr[0].get("isCent"), "currencyScale": _scale, "contractSize": pr[0].get("contractSize"), "volumeMin": pr[0].get("volumeMin"), "volumeStep": pr[0].get("volumeStep"), "volumeMax": pr[0].get("volumeMax"), "tickSize": pr[0].get("tickSize"), "tickValue": pr[0].get("tickValue"), "lastCycleAt": _iso_now(), "error": None, "configRunId": cfg.get("runId"),  "trailActive": decision.get("trailActive"), "trailBasketKey": decision.get("trailBasketKey"), "trailPeak": decision.get("trailPeak"), "trailFloor": decision.get("trailFloor"), "trailTrigger": decision.get("trailTrigger"), "trailSlPrice": decision.get("trailSlPrice"), "pair": cfg.get("pair"), "rrNextLot": decision.get("rrNextLot", state.get("rrNextLot")), "rrStreak": decision.get("rrStreak", state.get("rrStreak")), "rrLastTicket": decision.get("rrLastTicket", state.get("rrLastTicket")), "rrRiskUsd": decision.get("rrRiskUsd", state.get("rrRiskUsd")), "crossRunId": decision.get("crossRunId", state.get("crossRunId")), "crossBuyLot": decision.get("crossBuyLot", state.get("crossBuyLot")), "crossSellLot": decision.get("crossSellLot", state.get("crossSellLot")), "crossBuyDeficit": decision.get("crossBuyDeficit", state.get("crossBuyDeficit")), "crossSellDeficit": decision.get("crossSellDeficit", state.get("crossSellDeficit")), "crossPyramidDone": decision.get("crossPyramidDone", state.get("crossPyramidDone")), "crossLastEntryAt": decision.get("crossLastEntryAt", state.get("crossLastEntryAt")), "crossProcessedDeals": decision.get("crossProcessedDeals", state.get("crossProcessedDeals"))})
            # Balance fetched this cycle (same terminal); on failure this
            # only carries balanceError and the last good balance in
            # new_state (copied from state) is preserved.
            new_state.update(balance_fields)
            if new_state.get("accountCurrency") is None:
                new_state["accountCurrency"] = pr[0].get("accountCurrency") or state.get("accountCurrency")
            new_state["blocked"] = bool(decision.get("blocked"))
            new_state["balanceRefreshRequestedAt"] = None
            new_state["balanceRefreshAttemptedAt"] = _iso_now()
            new_state["workerId"] = WORKER_ID
            new_state["startAckRunId"] = cfg.get("runId")
            if opened_orders: new_state["openedOrders"] = opened_orders
            if order_verify is not None:
                new_state["orderVerify"] = order_verify
                if order_verify.get("ok") is False:
                    new_state["error"] = "order_verify_failed: opened order not found in positions re-read; not re-opened automatically"
            if close_verify is not None: new_state["closeVerify"] = close_verify
            if decision.get("commandAck"): new_state["commandAck"] = decision["commandAck"]
            if decision.get("disableBot"): new_state["disableBot"] = True; new_state["status"] = "stopped"
            api("/v1/worker/bot/state", body={"accountId": account_id, "userId": row.get("userId"), "state": new_state}, timeout=30)
            with ACTIVE_LOCK: ACTIVE[account_id] = creds
            if action != "none" or BOT_CYCLE_COUNT % 12 == 0:
                push_snapshot(pool, account_id, creds)
        except Exception as e:
            log("bot cycle failed: %s" % str(e)[:200])
            try:
                err_state = dict({k:v for k,v in state.items() if k not in ("disableBot","commandAck")},
                                 status="error", error=str(e)[:300], lastCycleAt=_iso_now(),
                                 configRunId=cfg.get("runId"), workerId=WORKER_ID, shard=SHARD)
                try:
                    if opened_orders:
                        err_state["openedOrders"] = opened_orders
                        err_state["partialOpen"] = True
                except Exception:
                    pass
                err_state.update(balance_fields)
                if err_state.get("accountCurrency") is None and state.get("accountCurrency"):
                    err_state["accountCurrency"] = state["accountCurrency"]
                api("/v1/worker/bot/state", body={"accountId": account_id, "userId": row.get("userId"),
                    "state": err_state}, timeout=20)
            except Exception:
                pass

    _write_status(botCycleFinishedAt=_iso_now(), phase="idle-between-cycles",
                  idleBalanceDeferred=idle_deferred)

def bot_loop(pool: TerminalPool) -> None:
    log("btc bot loop online shard=%s/%s magic=%s" % (SHARD, SHARDS, BOT_MAGIC))
    while not STOP.is_set():
        bot_cycle(pool)
        STOP.wait(5)


def heartbeat_loop(pool=None) -> None:
    ok = 0
    while not STOP.is_set():
        try:
            with ACTIVE_LOCK:
                accounts = list(ACTIVE.keys())
            st = _read_status()
            if not accounts:
                accounts = st.get("accounts") or []
            stamps = [t for t in (_parse_iso(st.get("botCycleStartedAt")),
                                  _parse_iso(st.get("botCycleFinishedAt"))) if t]
            cycle_age = (time.time() - max(stamps)) if stamps else None
            # Ready only if the parent bot loop cycled recently; a live
            # heartbeat child with a hung main thread reports ready=false.
            ready = bool(st.get("ready")) and cycle_age is not None and cycle_age <= CYCLE_STALE_SECONDS
            row = api(
                "/v1/worker/heartbeat",
                body={
                    "workerId": WORKER_ID,
                    "shard": SHARD,
                    "shards": SHARDS,
                    "accounts": accounts,
                    "version": WORKER_VERSION,
                    "models": list(MODELS),
                    "gitSha": os.environ.get("GITHUB_SHA") or None,
                    "dryRun": DRY_RUN,
                    "ready": ready,
                    "phase": st.get("phase") or "booting",
                    "botCycleAt": st.get("botCycleFinishedAt") or st.get("botCycleStartedAt"),
                    "botCycleAgeSec": round(cycle_age, 1) if cycle_age is not None else None,
                    "botCycleCount": st.get("botCycleCount"),
                    "accountsSeen": st.get("accountsSeen"),
                    "enabledSeen": st.get("enabledSeen"),
                    "deadlineAt": st.get("deadlineAt"),
                    "chainRequestedAt": st.get("chainRequestedAt"),
                },
                timeout=25,
            )
            ok += 1
            if ok == 1:
                log("heartbeat registered worker=%s models=%s lastSeenAt=%s" % (WORKER_ID, ",".join(MODELS), row.get("lastSeenAt")))
        except Exception as e:
            log("heartbeat failed: %s" % e)
        STOP.wait(20)


def snapshot_loop(pool: TerminalPool) -> None:
    index = 0
    while not STOP.is_set():
        STOP.wait(SNAPSHOT_INTERVAL)
        with ACTIVE_LOCK:
            items = list(ACTIVE.items())
        if not items:
            continue
        index = (index + 1) % len(items)
        account_id, creds = items[index]
        # Never switch terminal account just for a snapshot: switching
        # blocks bot cycles (POOL_LOCK) and causes IPC timeouts.
        cur = getattr(pool, "current", None) or {}
        if str(cur.get("login")) != str(creds.get("login")) or str(cur.get("server")) != str(creds.get("server")):
            continue
        push_snapshot(pool, account_id, creds)


def realtime_loop() -> None:
    url = (os.environ.get("MT5_SUPABASE_URL") or "").rstrip("/")
    key = os.environ.get("MT5_SUPABASE_KEY") or ""
    if not url or not key:
        log("realtime disabled, polling only")
        return
    try:
        import websocket
    except Exception:
        log("websocket-client not installed, polling only")
        return
    ws_url = url.replace("https://", "wss://").replace("http://", "ws://")
    ws_url += "/realtime/v1/websocket?apikey=%s&vsn=1.0.0" % key
    ref = 0
    while not STOP.is_set():
        try:
            ws = websocket.create_connection(ws_url, timeout=40)
            ref += 1
            ws.send(
                json.dumps(
                    {
                        "topic": "realtime:mt5:jobs",
                        "event": "phx_join",
                        "payload": {"config": {"broadcast": {"self": False}}},
                        "ref": str(ref),
                    }
                )
            )
            last_beat = time.time()
            while not STOP.is_set():
                try:
                    message = ws.recv()
                except Exception:
                    break
                if not message:
                    break
                if time.time() - last_beat > 25:
                    ref += 1
                    ws.send(
                        json.dumps(
                            {"topic": "phoenix", "event": "heartbeat", "payload": {}, "ref": str(ref)}
                        )
                    )
                    last_beat = time.time()
                try:
                    data = json.loads(message)
                except Exception:
                    continue
                if data.get("event") == "broadcast":
                    payload = data.get("payload") or {}
                    if payload.get("event") == "job":
                        WAKE.set()
            try:
                ws.close()
            except Exception:
                pass
        except Exception as e:
            log("realtime connection error: %s" % e)
            STOP.wait(5)


def main() -> int:
    if not API or not SECRET:
        log("MT5_API_URL and MT5_WORKER_SECRET are required")
        return 2
    log(
        "starting worker=%s shard=%s/%s duration=%ss dryRun=%s api=%s"
        % (WORKER_ID, SHARD, SHARDS, DURATION, DRY_RUN, API)
    )
    # Heartbeat in a SEPARATE PROCESS, before terminal pool/bot cycle:
    # MetaTrader5 initialize/IPC on the main thread can hold the GIL for
    # minutes, starving a heartbeat thread so live workers never
    # registered on the Cloudflare bridge (standalone diag heartbeat
    # from the same runner/secret worked). A child process cannot be
    # starved by terminal calls. No trades: heartbeat only.
    hb_child = None
    try:
        hb_child = subprocess.Popen([sys.executable, os.path.abspath(__file__), "--heartbeat-child"])
        log("heartbeat child pid=%s" % hb_child.pid)
    except Exception as e:
        log("heartbeat child spawn failed (%s); falling back to thread" % e)
        threading.Thread(target=heartbeat_loop, daemon=True).start()
    pool = TerminalPool(dry_run=DRY_RUN)
    threading.Thread(target=snapshot_loop, args=(pool,), daemon=True).start()
    threading.Thread(target=realtime_loop, daemon=True).start()

    global DEADLINE_TS
    deadline = time.time() + DURATION
    DEADLINE_TS = deadline
    _write_status(phase="booting", ready=False,
                  deadlineAt=datetime.fromtimestamp(deadline, timezone.utc).isoformat(),
                  startedAt=_iso_now())
    def claim_loop():
        processed = 0
        while time.time() < deadline and not STOP.is_set():
            try:
                claimed = claim()
            except Exception as e:
                log("claim failed: %s" % e)
                time.sleep(5)
                continue
            if claimed:
                process(pool, claimed)
                processed += 1
                continue
            WAKE.wait(POLL)
            WAKE.clear()
        log("claim loop finished, processed=%s" % processed)
    threading.Thread(target=claim_loop, daemon=True).start()
    # Bot loop on MAIN thread: MetaTrader5 initialize() hangs IPC when
    # called from a worker thread on some broker builds (JustMarkets
    # generic terminal); mt5_boot (main thread) connects fine.
    try:
        while time.time() < deadline:
            _request_chain(deadline)
            bot_cycle(pool)
            STOP.wait(5)
    except KeyboardInterrupt:
        pass
    finally:
        _write_status(phase="finished", ready=False)
        STOP.set()
        try:
            if hb_child and hb_child.poll() is None: hb_child.terminate()
        except Exception:
            pass
        log("worker finished")
    return 0


if __name__ == "__main__":
    if "--heartbeat-child" in sys.argv:
        heartbeat_loop()
        sys.exit(0)
    try:
        sys.exit(main())
    except Exception:
        traceback.print_exc()
        sys.exit(1)
