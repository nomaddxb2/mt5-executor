"""MetaTrader 5 terminal pool used by the GitHub Actions execution worker."""

from __future__ import annotations

import glob
import math
import os
import re
import subprocess
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

try:
    import MetaTrader5 as mt5
except Exception:  # pragma: no cover - Linux and dry runs
    mt5 = None

TERMINAL_PATH = os.environ.get(
    "MT5_TERMINAL_PATH", r"C:\mt5\terminal64.exe"
)
DEFAULT_DEVIATION = int(os.environ.get("MT5_DEVIATION", "30"))
WATCHLIST = [
    s.strip().upper()
    for s in os.environ.get(
        "MT5_WATCHLIST", "BTCUSD,XAUUSD"
    ).split(",")
    if s.strip()
]


class Mt5Error(RuntimeError):
    def __init__(self, message: str, code: str = "mt5_error", details: Any = None):
        super().__init__(message)
        self.code = code
        self.details = details


def _iso(ts: Optional[int]) -> Optional[str]:
    if not ts:
        return None
    return datetime.fromtimestamp(int(ts), tz=timezone.utc).isoformat().replace("+00:00", "Z")


def _num(value: Any, digits: int = 2) -> Any:
    if value is None:
        return None
    try:
        return round(float(value), digits)
    except Exception:
        return value


def _clamp(value: Any, lo: float, hi: float) -> float:
    try:
        n = float(value)
    except (TypeError, ValueError):
        return lo
    return max(lo, min(hi, n))


def _timeframe(name: str):
    if mt5 is None:
        return None
    table = {
        "M1": mt5.TIMEFRAME_M1,
        "M5": mt5.TIMEFRAME_M5,
        "M15": mt5.TIMEFRAME_M15,
        "M30": mt5.TIMEFRAME_M30,
        "H1": mt5.TIMEFRAME_H1,
        "H4": mt5.TIMEFRAME_H4,
        "D1": mt5.TIMEFRAME_D1,
    }
    return table.get(str(name or "M15").upper())


def _side(order_type: int) -> str:
    buy_types = {0, 2, 4}
    if mt5 is not None:
        buy_types = {
            mt5.ORDER_TYPE_BUY,
            mt5.ORDER_TYPE_BUY_LIMIT,
            mt5.ORDER_TYPE_BUY_STOP,
        }
    return "buy" if order_type in buy_types else "sell"


_SYMBOL_SUFFIXES = [
    "m", ".m", ".raw", "m.raw", ".m.raw", "z", ".z", ".a", ".pro", ".ecn", ".std",
    ".c", ".r", ".cash", ".mini", ".micro", ".plus", ".prime", ".zero", ".d", ".s",
    ".t", ".fx", ".spot", ".index", ".cfd", "-5", "#", "_i", ".i", ".sv", "_raw", "-raw",
    "c", ".cent", "cent", "_cent", "-cent",
]
_SYMBOL_PREFIXES = ["#", "x", "cfd", "fx", "mt5"]
_SYMBOL_ALIASES = {
    "XAGUSD": ["XAGUSD", "SILVER", "XAG/USD"],
    "BTCUSD": ["BTCUSD", "BTCUSDT", "XBTUSD", "XBTUSDT", "BITCOINUSD", "BITCOIN", "BTCUSDOLLAR"],
    "XAUUSD": ["XAUUSD", "GOLDUSD", "XAUUSDT", "GOLD", "XAU", "GOLDSPOT"],
    "ETHUSD": ["ETHUSD", "ETHUSDT", "ETHEREUM"],
    "US30": ["US30", "DJ30", "DOW30", "DOWJONES", "USA30", "WS30"],
    "NAS100": ["NAS100", "USTEC", "US100", "TECH100", "NDX100"],
    "SPX500": ["SPX500", "US500", "SP500", "SPX"],
    "GER40": ["GER40", "DE40", "DAX40", "GER30", "DE30"],
    "UK100": ["UK100", "FTSE100", "FTSE"],
    "JP225": ["JP225", "JPN225", "NIKKEI225", "NIKKEI"],
    "WTI": ["WTI", "USOIL", "CRUDEOIL", "CL"],
    "USOIL": ["USOIL", "WTI", "CRUDEOIL"],
}


def _norm_symbol(value: str) -> str:
    return re.sub(r"[^A-Z0-9]", "", str(value or "").upper())


def _symbol_score(requested: str, broker: str, aliases: List[str]) -> int:
    req = _norm_symbol(requested)
    got = _norm_symbol(broker)
    if not req or not got:
        return 0
    for alias in aliases:
        a = _norm_symbol(alias)
        if not a:
            continue
        if got == a:
            return 100
        if got.startswith(a) and len(got) - len(a) <= 8:
            return 86
        if got.endswith(a) and len(got) - len(a) <= 6:
            return 82
        if a in got and len(got) <= len(a) + 8:
            return 60
    return 0



def _row_dict(row):
    if isinstance(row, dict): return row
    if hasattr(row, "_asdict"): return row._asdict()
    return {k: getattr(row, k, None) for k in ("name","description","path","currency_base","currency_profit","currency_margin","trade_mode","visible","select","trade_contract_size","volume_min","volume_max","volume_step","trade_tick_size","trade_tick_value","digits","point")}

def _is_cent_name(name):
    n=str(name or "").lower()
    return n.endswith((".c","cent","_cent","-cent",".cent")) or "cent" in n

def _is_cent_currency(cur):
    return str(cur or "").strip().upper() in ("USC","USCENT","CENT","CENTS","USDc".upper())

def currency_scale(account_currency, symbol_name="", profit_currency=""):
    return 100.0 if (_is_cent_currency(account_currency) or _is_cent_currency(profit_currency)) else 1.0

def resolve_from_rows(requested, rows, account_currency=""):
    """Pick tradable broker symbol for BTCUSD/XAUUSD etc from terminal rows.
    Handles JustMarkets .m/.s/.ecn/.c, Exness m, prefixes, GOLD/BTC aliases,
    excludes .view/disabled, prefers cent variant only on cent accounts."""
    req_raw=str(requested or "").strip()
    req=_norm_symbol(req_raw)
    aliases=_SYMBOL_ALIASES.get(req,[req_raw])
    # If requested already a broker name e.g. BTCUSDm, its base pair aliases too
    for base,als in _SYMBOL_ALIASES.items():
        if req.startswith(base) and req!=base:
            aliases=list(dict.fromkeys([req_raw]+als)); break
    cent_account=_is_cent_currency(account_currency)
    best=None; best_key=None; candidates=[]
    for row in rows or []:
        d=_row_dict(row); name=str(d.get("name") or "")
        if not name: continue
        low=name.lower()
        if low.endswith(".view") or ".view" in low: continue
        tm=d.get("trade_mode")
        try: tm=int(tm) if tm is not None else 4
        except Exception: tm=4
        if tm==0: continue  # SYMBOL_TRADE_MODE_DISABLED
        score=_symbol_score(req_raw,name,aliases)
        # description / currency confirmation boosts, prevents BTCETH etc
        desc=str(d.get("description") or "").upper(); base=str(d.get("currency_base") or "").upper(); profit=str(d.get("currency_profit") or "").upper()
        if req.startswith("BTC"):
            if base in ("BTC","XBT"): score+=25
            elif base and base not in ("BTC","XBT"): score-=60
            if "BITCOIN" in desc: score+=15
            if profit in ("USD","USDT","USC"): score+=10
        elif req.startswith("XAU") or req.startswith("GOLD"):
            if base in ("XAU","GOLD"): score+=25
            elif base and base not in ("XAU","GOLD"): score-=60
            if "GOLD" in desc: score+=15
            if profit in ("USD","USDT","USC"): score+=10
        if score<50: continue
        candidates.append(name)
        cent=_is_cent_name(name) or _is_cent_currency(profit)
        if cent_account and cent: score+=30
        if cent_account and not cent: score-=25
        if not cent_account and cent: score-=30
        if tm==4: score+=20
        elif tm in (1,2): score+=2
        else: score-=20
        if d.get("visible") or d.get("select"): score+=3
        # exact requested wins; then shorter suffix
        key=(score, 1 if name.upper()==req_raw.upper() else 0, -len(name))
        if best_key is None or key>best_key:
            best_key=key; best=(name,d,score)
    if best and best_key[0]>=50:
        return {"name":best[0],"info":best[1],"score":best[2],"candidates":sorted(set(candidates))[:20]}
    return {"name":None,"info":None,"score":0,"candidates":sorted(set(candidates))[:20]}

def normalize_volume(volume, info):
    d=_row_dict(info) if info else {}
    try: v=float(volume or 0)
    except Exception: v=0.0
    vmin=float(d.get("volume_min") or 0.01); vmax=float(d.get("volume_max") or 100.0); step=float(d.get("volume_step") or 0.01)
    if step<=0: step=0.01
    v=max(vmin, v)
    v=math.ceil((v-1e-9)/step)*step
    v=min(vmax, v)
    # avoid float dust, keep up to 8dp for cent/micro steps
    return round(v,8)

class TerminalPool:
    def __init__(self, dry_run: bool = False):
        self.dry_run = dry_run or os.environ.get("MT5_DRY_RUN") == "1"
        self.current: Optional[Dict[str, Any]] = None
        self.connected_at: Optional[float] = None
        self._symbol_cache: Dict[str, Any] = {}
        self._symbol_rows_cache = None
        self._symbol_rows_at = 0.0

    def _identity_ok(self, credentials):
        """Strict terminal identity: actual login AND server must match.
        Cached self.current is never proof (account mixing guard)."""
        if self.dry_run:
            return True
        if mt5 is None:
            return False
        try:
            ai = mt5.account_info(); ti = mt5.terminal_info()
        except Exception:
            return False
        if ai is None or ti is None:
            return False
        return (str(getattr(ai, "login", "")) == str(credentials.get("login"))
                and str(getattr(ai, "server", "")).strip().lower() == str(credentials.get("server") or "").strip().lower()
                and bool(getattr(ti, "connected", False)))

    def _verify_identity(self, credentials):
        if not self._identity_ok(credentials):
            actual = None
            try:
                ai = mt5.account_info() if mt5 is not None else None
                actual = ("***%s/%s" % (str(getattr(ai, "login", ""))[-3:], getattr(ai, "server", None))) if ai else None
            except Exception:
                pass
            self.current = None
            raise Mt5Error("Account identity mismatch: terminal is %s, expected ***%s/%s; order blocked" % (actual, str(credentials.get("login"))[-3:], credentials.get("server")), "account_mismatch")

    # ---------------------------------------------------------------- session
    def connect(self, credentials: Dict[str, Any], fast: bool = False) -> Dict[str, Any]:
        # fast=True is ONLY for idle balance refreshes that need a
        # terminal switch: fewer/shorter initialize attempts and no
        # second direct round, so one idle switch is bounded well under
        # the worker's cycle-stale limit instead of ~9+ min worst case.
        # Identity verification (_identity_ok/_verify_identity) is
        # identical in both modes; trading always uses fast=False.
        if self.dry_run:
            self.current = dict(credentials)
            self.connected_at = time.time()
            return {
                "connected": True,
                "mode": "dry-run",
                "login": str(credentials.get("login")),
                "server": credentials.get("server"),
                "latencyMs": 1,
                "terminal": {"name": "MT5 dry-run", "build": 0},
            }
        if mt5 is None:
            raise Mt5Error("MetaTrader5 package is not available on this host", "mt5_missing")
        key = (str(credentials.get("login")), str(credentials.get("server")))
        if self.current and (str(self.current.get("login")), str(self.current.get("server"))) == key and self._identity_ok(credentials):
            return self.status(credentials)
        self.current = None  # switching/failed connect must not retain old account
        self._symbol_cache.clear()
        self._symbol_rows_cache = None
        self._symbol_rows_at = 0.0
        started = time.time()
        timeout_ms = int(os.environ.get("MT5_CONNECT_TIMEOUT_MS", "30000"))
        last_code, last_message = -1, "unknown"
        def _direct():
            """Initialize with explicit login/server (same route mt5_boot
            proves works). Attach-only + mt5.login hangs IPC on some
            brokers (JustMarkets generic terminal)."""
            ok = False
            for attempt in range(1 if fast else 4):
                try:
                    ok = mt5.initialize(path=TERMINAL_PATH, login=int(credentials.get("login")),
                                        password=str(credentials.get("password") or ""),
                                        server=str(credentials.get("server") or ""),
                                        timeout=30000 if fast else 60000, portable=True)
                except Exception as exc:
                    print("[mt5-pool] direct initialize exception=%s" % exc, flush=True)
                    ok = False
                print("[mt5-pool] direct initialize attempt=%s ok=%s error=%s" % (attempt, ok, mt5.last_error()), flush=True)
                if ok:
                    break
                try: mt5.shutdown()
                except Exception: pass
                time.sleep(3)
            if not ok:
                return False
            ai = mt5.account_info(); ti = mt5.terminal_info()
            print("[mt5-pool] account=%s server=%s trade_allowed=%s connected=%s" % (
                getattr(ai, "login", None), getattr(ai, "server", None),
                getattr(ti, "trade_allowed", None), getattr(ti, "connected", None)), flush=True)
            return self._identity_ok(credentials) and ti is not None and bool(getattr(ti, "trade_allowed", False))
        # Attach to terminal mt5_boot logged in via start.ini (direct
        # initialize login IPC-times-out on JustMarkets; ini route works).
        try:
            if mt5.initialize(path=TERMINAL_PATH, timeout=10000 if fast else 20000, portable=True):
                ai = mt5.account_info(); ti = mt5.terminal_info()
                print("[mt5-pool] attach account=%s server=%s trade_allowed=%s" % (
                    getattr(ai, "login", None), getattr(ai, "server", None),
                    getattr(ti, "trade_allowed", None)), flush=True)
                if self._identity_ok(credentials):
                    if ti is not None and bool(getattr(ti, "trade_allowed", False)):
                        self.current = dict(credentials); self.connected_at = time.time()
                        return {"connected": True, "mode": "live", "login": str(credentials.get("login")),
                                "server": credentials.get("server"),
                                "latencyMs": int((time.time() - started) * 1000),
                                "terminal": self._terminal_info()}
                    # Logged in but AutoTrading off: restart with experts
                    # config (AllowLiveTrading=1), then attach again.
                    print("[mt5-pool] AutoTrading off, restarting with experts config", flush=True)
                    try: mt5.shutdown()
                    except Exception: pass
                    if self._restart_with_experts(credentials):
                        self.current = dict(credentials); self.connected_at = time.time()
                        return {"connected": True, "mode": "live", "login": str(credentials.get("login")),
                                "server": credentials.get("server"),
                                "latencyMs": int((time.time() - started) * 1000),
                                "terminal": self._terminal_info()}
            print("[mt5-pool] attach failed error=%s" % (mt5.last_error(),), flush=True)
        except Exception as exc:
            print("[mt5-pool] attach exception=%s" % exc, flush=True)
        # Mirror mt5_boot exactly: kill any leftover terminal first.
        # Attaching initialize() to a terminal left running by boot hangs
        # IPC on JustMarkets; a fresh terminal + direct login works.
        try: mt5.shutdown()
        except Exception: pass
        try:
            subprocess.run(["taskkill", "/F", "/IM", "terminal64.exe"],
                           capture_output=True, text=True, timeout=25)
        except Exception:
            pass
        time.sleep(2)
        ok = _direct()
        if not ok:
            try: mt5.shutdown()
            except Exception: pass
            print("[mt5-pool] direct failed, restarting terminal with experts config", flush=True)
            ok = self._restart_with_experts(credentials)
            print("[mt5-pool] restart result=%s" % ok, flush=True)
            if not ok and not fast:
                try: mt5.shutdown()
                except Exception: pass
                ok = _direct()
                if not ok:
                    error = mt5.last_error()
                    if error: last_code, last_message = error
                    try: mt5.shutdown()
                    except Exception: pass
        if not ok:
            raise Mt5Error(
                "MT5 initialize failed: %s" % last_message,
                "mt5_connect_failed",
                {
                    "code": last_code,
                    "message": last_message,
                    "path": TERMINAL_PATH,
                    "terminalRunning": self._terminal_running(),
                    "logs": self._tail_logs(),
                },
            )
        self.current = dict(credentials)
        self.connected_at = time.time()
        return {
            "connected": True,
            "mode": "live",
            "login": str(credentials.get("login")),
            "server": credentials.get("server"),
            "latencyMs": int((time.time() - started) * 1000),
            "terminal": self._terminal_info(),
        }

    def _terminal_running(self) -> bool:
        try:
            out = subprocess.run(
                ["tasklist", "/FI", "IMAGENAME eq terminal64.exe"],
                capture_output=True,
                text=True,
                timeout=15,
            )
            return "terminal64.exe" in (out.stdout or "")
        except Exception:
            return False

    def _launch_terminal(self) -> None:
        if not os.path.exists(TERMINAL_PATH):
            raise Mt5Error("Terminal not found at %s" % TERMINAL_PATH, "mt5_missing")
        subprocess.Popen(
            [TERMINAL_PATH, "/portable"],
            cwd=os.path.dirname(TERMINAL_PATH),
            close_fds=True,
        )
        time.sleep(5)

    def _tail_logs(self, limit: int = 20) -> List[str]:
        try:
            files = sorted(
                glob.glob(os.path.join(os.path.dirname(TERMINAL_PATH), "logs", "*.log")),
                key=os.path.getmtime,
            )
            if not files:
                return []
            with open(files[-1], "r", encoding="utf-8", errors="replace") as handle:
                lines = handle.readlines()
            return [line.rstrip() for line in lines[-limit:]]
        except Exception:
            return []

    def _ensure(self, credentials: Dict[str, Any], fast: bool = False) -> None:
        if self.dry_run:
            self.current = dict(credentials)
            return
        key = (str(credentials.get("login")), str(credentials.get("server")))
        if self.current and (str(self.current.get("login")), str(self.current.get("server"))) == key:
            if mt5 is None:
                return
            if self._identity_ok(credentials):
                return
            print("[mt5-pool] identity mismatch/lost, reconnecting", flush=True)
            print("[mt5-pool] IPC lost, reconnecting", flush=True)
            self.current = None
            self._symbol_cache.clear()
            self._symbol_rows_cache = None
            self._symbol_rows_at = 0.0
        self.connect(credentials, fast=fast)
        self._verify_identity(credentials)

    def _terminal_info(self) -> Dict[str, Any]:
        if self.dry_run or mt5 is None:
            return {"name": "MT5 dry-run", "build": 0, "company": "MT5 Bridge"}
        info = mt5.terminal_info()
        if info is None:
            return {}
        d = info._asdict()
        return {
            "name": d.get("name"),
            "build": d.get("build"),
            "company": d.get("company"),
            "path": d.get("path"),
            "connected": d.get("connected"),
            "tradeAllowed": d.get("trade_allowed"),
        }

    # ---------------------------------------------------------------- reads
    def account(self, credentials: Dict[str, Any], fast: bool = False) -> Dict[str, Any]:
        self._ensure(credentials, fast=fast)
        if self.dry_run:
            return self._dry_account(credentials)
        info = mt5.account_info()
        if info is None:
            code, message = mt5.last_error()
            raise Mt5Error("account_info failed: %s" % message, "mt5_account_failed", {"code": code})
        d = info._asdict()
        return {
            "login": str(d.get("login")),
            "server": d.get("server"),
            "name": d.get("name"),
            "currency": d.get("currency"),
            "balance": _num(d.get("balance")),
            "credit": _num(d.get("credit")),
            "equity": _num(d.get("equity")),
            "margin": _num(d.get("margin")),
            "freeMargin": _num(d.get("margin_free")),
            "marginLevel": _num(d.get("margin_level")),
            "leverage": d.get("leverage"),
            "profit": _num(d.get("profit")),
            "openPositions": len(mt5.positions_get() or []),
            "pendingOrders": len(mt5.orders_get() or []),
            "mode": "live",
        }

    def margin_calc(self, credentials: Dict[str, Any], symbol: str, side: str, volume: float, price: float) -> float:
        self._ensure(credentials)
        self._verify_identity(credentials)
        if self.dry_run or mt5 is None:
            return 0.0
        m = mt5.order_calc_margin(mt5.ORDER_TYPE_BUY if side == "buy" else mt5.ORDER_TYPE_SELL,
                                  symbol, float(volume), float(price))
        return float(m or 0)

    def positions(self, credentials: Dict[str, Any]) -> List[Dict[str, Any]]:
        self._ensure(credentials)
        if self.dry_run:
            return []
        rows = mt5.positions_get() or []
        out = []
        for p in rows:
            d = p._asdict()
            out.append(
                {
                    "ticket": d.get("ticket"),
                    "symbol": d.get("symbol"),
                    "side": _side(d.get("type")),
                    "volume": _num(d.get("volume")),
                    "openPrice": _num(d.get("price_open"), 5),
                    "currentPrice": _num(d.get("price_current"), 5),
                    "stopLoss": _num(d.get("sl"), 5) or None,
                    "takeProfit": _num(d.get("tp"), 5) or None,
                    "profit": _num(d.get("profit")),
                    "swap": _num(d.get("swap")),
                    "commission": 0,
                    "comment": d.get("comment") or "",
                    "magic": d.get("magic") or 0,
                    "openedAt": _iso(d.get("time")),
                }
            )
        return out

    def orders(self, credentials: Dict[str, Any]) -> List[Dict[str, Any]]:
        self._ensure(credentials)
        if self.dry_run:
            return []
        rows = mt5.orders_get() or []
        out = []
        for o in rows:
            d = o._asdict()
            otype = d.get("type")
            if mt5 is not None and otype in (mt5.ORDER_TYPE_BUY_LIMIT, mt5.ORDER_TYPE_SELL_LIMIT):
                kind = "limit"
            else:
                kind = "stop"
            out.append(
                {
                    "ticket": d.get("ticket"),
                    "symbol": d.get("symbol"),
                    "side": _side(otype),
                    "type": kind,
                    "volume": _num(d.get("volume_current") or d.get("volume_initial")),
                    "price": _num(d.get("price_open"), 5),
                    "stopLoss": _num(d.get("sl"), 5) or None,
                    "takeProfit": _num(d.get("tp"), 5) or None,
                    "status": "placed",
                    "comment": d.get("comment") or "",
                    "createdAt": _iso(d.get("time_setup")),
                }
            )
        return out

    def history(self, credentials: Dict[str, Any], query: Dict[str, Any]) -> Dict[str, Any]:
        self._ensure(credentials)
        if self.dry_run:
            return {"deals": [], "count": 0, "mode": "dry-run"}
        limit = int(query.get("limit") or 100)
        frm = _parse_time(query.get("from"))
        to = _parse_time(query.get("to"))
        if frm is None:
            frm = datetime(2000, 1, 1, tzinfo=timezone.utc)
        if to is None:
            to = datetime.now(timezone.utc)
        rows = mt5.history_deals_get(frm, to) or []
        magic = query.get("magic")
        if magic not in (None, ""):
            try:
                wanted_magic = int(magic)
                rows = [d for d in rows if int(getattr(d, "magic", 0) or 0) == wanted_magic]
            except (TypeError, ValueError):
                pass
        out = []
        for deal in rows[-limit:]:
            d = deal._asdict()
            out.append(
                {
                    "id": str(d.get("ticket")),
                    "ticket": d.get("position_id") or d.get("order"),
                    "positionId": d.get("position_id"),
                    "magic": int(d.get("magic") or 0),
                    "entry": d.get("entry"),
                    "symbol": d.get("symbol"),
                    "side": "buy" if d.get("type") in (0, 2) else "sell",
                    "volume": _num(d.get("volume")),
                    "openPrice": None,
                    "closePrice": _num(d.get("price"), 5),
                    "profit": _num(d.get("profit")),
                    "commission": _num(d.get("commission")),
                    "swap": _num(d.get("swap")),
                    "comment": d.get("comment") or "",
                    "openedAt": None,
                    "closedAt": _iso(d.get("time")),
                }
            )
        out.reverse()
        return {"deals": out, "count": len(out), "mode": "live"}

    def history_positions(self, credentials: Dict[str, Any], magics: Any = None, since: Any = None) -> Dict[str, Any]:
        self._ensure(credentials)
        if self.dry_run or mt5 is None:
            return {"positions": [], "count": 0, "mode": "dry-run"}
        wanted = set()
        for value in magics or []:
            try:
                wanted.add(int(value))
            except (TypeError, ValueError):
                continue
        since_dt = _parse_time(since)
        if since_dt is not None and since_dt.tzinfo is None:
            since_dt = since_dt.replace(tzinfo=timezone.utc)
        now = datetime.now(timezone.utc)
        frm = (since_dt - timedelta(days=2)) if since_dt else (now - timedelta(days=30))
        rows = mt5.history_deals_get(frm, now)
        if rows is None:
            code, message = mt5.last_error()
            raise Mt5Error("history_deals_get failed: %s" % message, "mt5_history_failed", {"code": code})
        groups: Dict[int, List[Dict[str, Any]]] = {}
        for deal in rows:
            d = deal._asdict()
            position_id = int(d.get("position_id") or 0)
            if not position_id:
                continue
            groups.setdefault(position_id, []).append(d)
        out = []
        for position_id, deals in groups.items():
            deals.sort(key=lambda d: int(d.get("time") or 0))
            magic = 0
            for d in deals:
                candidate = int(d.get("magic") or 0)
                if candidate and (not wanted or candidate in wanted):
                    magic = candidate
                    break
            if wanted and magic not in wanted:
                continue
            entries = [d for d in deals if int(d.get("entry") if d.get("entry") is not None else -1) == 0]
            exits = [d for d in deals if int(d.get("entry") if d.get("entry") is not None else -1) in (1, 3)]
            if not entries:
                entries = [deals[0]]
                exits = deals[1:]
            if not exits:
                continue
            net = 0.0
            for d in deals:
                deal_type = int(d.get("type") if d.get("type") is not None else -1)
                volume = float(d.get("volume") or 0)
                if deal_type == 0:
                    net += volume
                elif deal_type == 1:
                    net -= volume
            if abs(net) > 1e-8:
                continue
            pnl = 0.0
            for d in deals:
                try:
                    pnl += float(d.get("profit") or 0) + float(d.get("commission") or 0) + float(d.get("swap") or 0)
                except (TypeError, ValueError):
                    continue
            entry = entries[0]
            exit_deal = exits[-1]
            opened_at = _iso(min(int(d.get("time") or 0) for d in entries) or None)
            closed_at = _iso(max(int(d.get("time") or 0) for d in exits) or None)
            if since_dt is not None and closed_at:
                try:
                    closed_dt = datetime.fromisoformat(closed_at.replace("Z", "+00:00"))
                    if closed_dt < since_dt:
                        continue
                except ValueError:
                    pass
            out.append(
                {
                    "ticket": position_id,
                    "positionId": position_id,
                    "magic": magic,
                    "symbol": entry.get("symbol") or exit_deal.get("symbol"),
                    "side": "buy" if int(entry.get("type")) == 0 else "sell",
                    "volume": round(sum(float(d.get("volume") or 0) for d in entries), 2),
                    "openPrice": _num(entry.get("price"), 5),
                    "closePrice": _num(exit_deal.get("price"), 5),
                    "pnl": round(pnl, 2),
                    "openedAt": opened_at,
                    "closedAt": closed_at,
                    "comment": exit_deal.get("comment") or "",
                    "deals": len(deals),
                    "source": "mt5",
                }
            )
        out.sort(key=lambda r: r.get("closedAt") or "")
        return {"positions": out, "count": len(out), "mode": "live"}

    def ticks(self, credentials: Dict[str, Any], symbol: str, count: int = 400) -> Dict[str, Any]:
        self._ensure(credentials)
        if self.dry_run or mt5 is None:
            return {"available": False, "ticks": 0}
        broker = self._resolve(symbol)
        mt5.symbol_select(broker, True)
        flags = getattr(mt5, "COPY_TICKS_ALL", 0)
        rows = mt5.copy_ticks_from_pos(broker, 0, int(count), flags)
        if rows is None or len(rows) == 0:
            return {"available": False, "ticks": 0, "brokerSymbol": broker}
        buy_flag = int(getattr(mt5, "TICK_FLAG_BUY", 32))
        sell_flag = int(getattr(mt5, "TICK_FLAG_SELL", 64))
        buy_vol = sell_vol = 0.0
        up = down = flat = 0
        last_mid = None
        for row in rows:
            if hasattr(row, "_asdict"):
                d = row._asdict()
            elif getattr(row, "dtype", None) is not None and getattr(row.dtype, "names", None):
                d = {key: row[key] for key in row.dtype.names}
            else:
                d = dict(row)
            volume = float(d.get("volume_real") or d.get("volume") or 0.0) or 1.0
            flag = int(d.get("flags") or 0)
            bid = float(d.get("bid") or 0.0)
            ask = float(d.get("ask") or 0.0)
            mid = (bid + ask) / 2.0 if bid and ask else float(d.get("last") or 0.0)
            if flag & buy_flag:
                buy_vol += volume
            elif flag & sell_flag:
                sell_vol += volume
            elif last_mid is not None and mid:
                if mid > last_mid:
                    buy_vol += volume
                    up += 1
                elif mid < last_mid:
                    sell_vol += volume
                    down += 1
                else:
                    flat += 1
            if mid:
                last_mid = mid
        total = buy_vol + sell_vol
        delta = buy_vol - sell_vol
        return {
            "available": total > 0,
            "brokerSymbol": broker,
            "ticks": int(len(rows)),
            "buyVolume": round(buy_vol, 2),
            "sellVolume": round(sell_vol, 2),
            "tickDelta": round(delta, 2),
            "tickDeltaRatio": round(delta / total, 4) if total else 0.0,
            "upTicks": up,
            "downTicks": down,
            "flatTicks": flat,
        }

    def depth(self, credentials: Dict[str, Any], symbol: str, levels: int = 8) -> Dict[str, Any]:
        self._ensure(credentials)
        if self.dry_run or mt5 is None:
            return {"available": False, "bids": [], "asks": []}
        broker = self._resolve(symbol)
        mt5.symbol_select(broker, True)
        added = False
        try:
            added = bool(mt5.market_book_add(broker))
            raw = mt5.market_book_get(broker) or []
        except Exception:
            raw = []
        finally:
            if added:
                try:
                    mt5.market_book_release(broker)
                except Exception:
                    pass
        buy_type = int(getattr(mt5, "BOOK_TYPE_BUY", 0))
        sell_type = int(getattr(mt5, "BOOK_TYPE_SELL", 1))
        bids: List[Dict[str, float]] = []
        asks: List[Dict[str, float]] = []
        for row in raw:
            if hasattr(row, "_asdict"):
                d = row._asdict()
            elif getattr(row, "dtype", None) is not None and getattr(row.dtype, "names", None):
                d = {key: row[key] for key in row.dtype.names}
            else:
                d = dict(row)
            price = float(d.get("price") or 0.0)
            volume = float(d.get("volume") or 0.0)
            kind = int(d.get("type") or 0)
            if price <= 0 or volume <= 0:
                continue
            if kind == sell_type:
                asks.append({"price": price, "volume": volume})
            elif kind == buy_type:
                bids.append({"price": price, "volume": volume})
        bids.sort(key=lambda x: x["price"], reverse=True)
        asks.sort(key=lambda x: x["price"])
        bids = bids[:levels]
        asks = asks[:levels]
        bid_depth = sum(x["volume"] for x in bids)
        ask_depth = sum(x["volume"] for x in asks)
        total = bid_depth + ask_depth
        return {
            "available": bool(bids or asks),
            "brokerSymbol": broker,
            "bids": bids,
            "asks": asks,
            "bidDepth": round(bid_depth, 2),
            "askDepth": round(ask_depth, 2),
            "depthImbalance": round((bid_depth - ask_depth) / total, 4) if total else 0.0,
            "bestBid": bids[0]["price"] if bids else None,
            "bestAsk": asks[0]["price"] if asks else None,
        }

    def orderflow(self, credentials: Dict[str, Any], symbol: str, quote: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        self._ensure(credentials)
        if self.dry_run or mt5 is None or os.environ.get("MT5_ORDERFLOW", "1") == "0":
            return {"available": False, "notes": ["Orderflow disabled"]}
        notes: List[str] = []
        tick_data: Dict[str, Any] = {}
        depth_data: Dict[str, Any] = {}
        try:
            tick_data = self.ticks(credentials, symbol, 500)
        except Exception as e:
            notes.append("ticks: %s" % str(e)[:80])
        try:
            depth_data = self.depth(credentials, symbol, 8)
        except Exception as e:
            notes.append("depth: %s" % str(e)[:80])
        broker = tick_data.get("brokerSymbol") or depth_data.get("brokerSymbol") or symbol
        bars: List[Dict[str, Any]] = []
        try:
            bars = self.rates(credentials, symbol, "M5", 120)
        except Exception:
            bars = []
        m1_bars: List[Dict[str, Any]] = []
        try:
            m1_bars = self.rates(credentials, symbol, "M1", 120)
        except Exception:
            m1_bars = []

        def _delta(rows: List[Dict[str, Any]], lookback: int = 24):
            delta = 0.0
            volume_total = 0.0
            absorb = 0.0
            if not rows:
                return 0.0, 0.0, 0.0
            recent = rows[-40:]
            vols = [float(b.get("tickVolume") or 0) for b in recent]
            mean_vol = sum(vols) / len(vols) if vols else 0.0
            var = sum((v - mean_vol) ** 2 for v in vols) / len(vols) if vols else 0.0
            sd = math.sqrt(var) if var > 0 else 0.0
            for b in recent[-lookback:]:
                high = float(b.get("high") or 0)
                low = float(b.get("low") or 0)
                close = float(b.get("close") or 0)
                volume = float(b.get("tickVolume") or 0)
                rng = high - low
                pos = ((close - low) / rng) if rng > 0 else 0.5
                bar_delta = volume * (2.0 * pos - 1.0)
                delta += bar_delta
                volume_total += volume
                if mean_vol > 0 and volume > mean_vol + 1.5 * sd and rng > 0:
                    absorb += (-bar_delta) * 0.15
            return delta, volume_total, absorb

        bar_delta, bar_volume, absorption = _delta(bars)
        m1_delta, m1_volume, m1_absorption = _delta(m1_bars)
        bar_delta_ratio = (bar_delta / bar_volume) if bar_volume else 0.0
        m1_delta_ratio = (m1_delta / m1_volume) if m1_volume else 0.0
        depth_imbalance = float(depth_data.get("depthImbalance") or 0.0)
        tick_ratio = float(tick_data.get("tickDeltaRatio") or 0.0)
        depth_available = bool(depth_data.get("available"))
        tick_available = bool(tick_data.get("available")) and int(tick_data.get("ticks") or 0) > 0
        bar_available = bool(bar_volume)
        m1_available = bool(m1_volume)
        parts = []
        if depth_available:
            parts.append((depth_imbalance, 0.35))
        if tick_available:
            parts.append((tick_ratio, 0.25))
        if bar_available:
            parts.append((_clamp(bar_delta_ratio + absorption, -1.0, 1.0), 0.25))
        if m1_available:
            parts.append((_clamp(m1_delta_ratio + m1_absorption, -1.0, 1.0), 0.15))
        total_weight = sum(w for _, w in parts)
        score = sum(v * w for v, w in parts) / total_weight if total_weight else 0.0
        quality = min(1.0, total_weight / 1.0)
        pressure = "buyers" if score > 0.15 else "sellers" if score < -0.15 else "balanced"
        bid = float((quote or {}).get("bid") or depth_data.get("bestBid") or 0.0)
        ask = float((quote or {}).get("ask") or depth_data.get("bestAsk") or 0.0)
        if depth_data.get("available"):
            notes.append("DOM %s: bid %.2f vs ask %.2f" % (pressure, depth_data.get("bidDepth") or 0, depth_data.get("askDepth") or 0))
        if tick_data.get("available"):
            notes.append("Ticks %s: delta %+.2f (%+.1f%%)" % (pressure, tick_data.get("tickDelta") or 0, tick_ratio * 100))
        if bar_delta_ratio:
            notes.append("M5 volume delta %+.1f%%" % (bar_delta_ratio * 100))
        if m1_delta_ratio:
            notes.append("M1 volume delta %+.1f%%" % (m1_delta_ratio * 100))
        if quality:
            notes.append("Orderflow quality %.0f%%" % (quality * 100))
        return {
            "available": bool(tick_data.get("available") or depth_data.get("available") or bar_available or m1_available),
            "symbol": symbol,
            "brokerSymbol": broker,
            "score": round(score, 4),
            "pressure": pressure,
            "depthImbalance": round(depth_imbalance, 4),
            "tickDeltaRatio": round(tick_ratio, 4),
            "barDeltaRatio": round(bar_delta_ratio, 4),
            "m1DeltaRatio": round(m1_delta_ratio, 4),
            "absorption": round(absorption, 4),
            "m1Absorption": round(m1_absorption, 4),
            "quality": round(quality, 3),
            "depthAvailable": depth_available,
            "tickAvailable": tick_available,
            "barAvailable": bar_available,
            "tickDelta": tick_data.get("tickDelta"),
            "buyVolume": tick_data.get("buyVolume"),
            "sellVolume": tick_data.get("sellVolume"),
            "bidDepth": depth_data.get("bidDepth"),
            "askDepth": depth_data.get("askDepth"),
            "bids": depth_data.get("bids") or [],
            "asks": depth_data.get("asks") or [],
            "spread": round(ask - bid, 6) if bid and ask else None,
            "notes": notes[:6],
        }

    def symbols(self, credentials: Dict[str, Any], query: Dict[str, Any]) -> Dict[str, Any]:
        self._ensure(credentials)
        if self.dry_run:
            return {"symbols": [], "count": 0, "mode": "dry-run"}
        search = str(query.get("search") or "").upper()
        limit = int(query.get("limit") or 200)
        rows = mt5.symbols_get() or []
        out = []
        for s in rows:
            d = s._asdict()
            name = d.get("name") or ""
            desc = d.get("description") or ""
            if search and search not in name.upper() and search not in desc.upper():
                continue
            out.append(
                {
                    "name": name,
                    "description": desc,
                    "digits": d.get("digits"),
                    "point": d.get("point"),
                    "contractSize": d.get("trade_contract_size"),
                    "minVolume": d.get("volume_min"),
                    "maxVolume": d.get("volume_max"),
                    "volumeStep": d.get("volume_step"),
                    "tickSize": d.get("trade_tick_size"), "tickValue": d.get("trade_tick_value"),
                    "currencyBase": d.get("currency_base"), "currencyProfit": d.get("currency_profit"),
                    "currencyMargin": d.get("currency_margin"), "tradeMode": d.get("trade_mode"),
                    "visible": d.get("visible"), "path": d.get("path"),
                }
            )
            if len(out) >= limit:
                break
        return {"symbols": out, "count": len(out), "mode": "live"}

    def prices(self, credentials: Dict[str, Any], symbols: List[str]) -> Dict[str, Any]:
        self._ensure(credentials)
        if self.dry_run:
            return {"prices": [], "count": 0, "mode": "dry-run"}
        wanted = [s.strip().upper() for s in symbols if s and s.strip()]
        if not wanted:
            wanted = WATCHLIST
        out = []
        errors = []
        for name in wanted:
            try:
                broker = self._resolve(name)
            except Mt5Error as e:
                errors.append({"symbol": name, "error": str(e), "code": getattr(e,"code",None), "candidates": (e.details or {}).get("candidates") if isinstance(e.details,dict) else []})
                continue
            tick = self._tick(broker)
            if tick is None or not tick.bid or not tick.ask:
                errors.append({"symbol": name, "brokerSymbol": broker, "error": "No tick for resolved symbol %s (requested %s) on this account" % (broker,name), "code": "symbol_unavailable"})
                continue
            info = mt5.symbol_info(broker)
            digits = info.digits if info else 5
            out.append(
                {
                    "symbol": name,
                    "brokerSymbol": broker,
                    "bid": round(float(tick.bid), digits),
                    "ask": round(float(tick.ask), digits),
                    "spread": round(float(tick.ask) - float(tick.bid), digits),
                    "contractSize": float(getattr(info, "trade_contract_size", 1) or 1) if info else 1,
                    "point": float(getattr(info, "point", 0.01) or 0.01) if info else 0.01,
                    "stopsLevel": int(getattr(info, "trade_stops_level", 0) or 0) if info else 0,
                    "freezeLevel": int(getattr(info, "trade_freeze_level", 0) or 0) if info else 0,
                    "time": _iso(tick.time),
                    "resolvedSymbol": broker,
                    "description": getattr(info,"description",None) if info else None,
                    "digits": digits,
                    "tickSize": float(getattr(info,"trade_tick_size",0) or getattr(info,"point",0.01) or 0.01) if info else 0.01,
                    "tickValue": float(getattr(info,"trade_tick_value",0) or 0) if info else 0,
                    "volumeMin": float(getattr(info,"volume_min",0.01) or 0.01) if info else 0.01,
                    "volumeMax": float(getattr(info,"volume_max",100) or 100) if info else 100,
                    "volumeStep": float(getattr(info,"volume_step",0.01) or 0.01) if info else 0.01,
                    "currencyBase": getattr(info,"currency_base",None) if info else None,
                    "currencyProfit": getattr(info,"currency_profit",None) if info else None,
                    "currencyMargin": getattr(info,"currency_margin",None) if info else None,
                    "accountCurrency": self._account_currency(),
                    "isCent": _is_cent_currency(self._account_currency()) or _is_cent_name(broker),
                    "currencyScale": currency_scale(self._account_currency(), broker, getattr(info,"currency_profit",None) if info else None),
                    "tradeMode": int(getattr(info,"trade_mode",4) or 0) if info else None,
                }
            )
        return {"prices": out, "count": len(out), "errors": errors, "mode": "live"}

    def rates(self, credentials: Dict[str, Any], symbol: str, timeframe: str = "M15", count: int = 300) -> List[Dict[str, Any]]:
        self._ensure(credentials)
        if self.dry_run or mt5 is None:
            return []
        broker = self._resolve(symbol)
        tf = _timeframe(timeframe)
        if tf is None:
            raise Mt5Error("Unsupported timeframe: %s" % timeframe, "invalid_timeframe")
        mt5.symbol_select(broker, True)
        rows = mt5.copy_rates_from_pos(broker, tf, 0, int(count))
        if rows is None:
            code, message = mt5.last_error()
            raise Mt5Error("copy_rates failed for %s: %s" % (broker, message), "rates_failed", {"code": code})
        out = []
        for row in rows:
            out.append({
                "time": _iso(int(row["time"])),
                "open": float(row["open"]),
                "high": float(row["high"]),
                "low": float(row["low"]),
                "close": float(row["close"]),
                "tickVolume": float(row["tick_volume"]),
                "spread": float(row["spread"]),
            })
        return out

    def rates_range(self, credentials: Dict[str, Any], symbol: str, timeframe: str = "M15", start: Any = None, end: Any = None) -> List[Dict[str, Any]]:
        self._ensure(credentials)
        if self.dry_run or mt5 is None:
            return []
        broker = self._resolve(symbol)
        tf = _timeframe(timeframe)
        if tf is None:
            raise Mt5Error("Unsupported timeframe: %s" % timeframe, "invalid_timeframe")
        start_dt = _parse_time(start)
        end_dt = _parse_time(end) or datetime.now(timezone.utc)
        if start_dt is None:
            raise Mt5Error("Invalid range start", "invalid_range")
        if start_dt.tzinfo is None:
            start_dt = start_dt.replace(tzinfo=timezone.utc)
        if end_dt.tzinfo is None:
            end_dt = end_dt.replace(tzinfo=timezone.utc)
        if end_dt <= start_dt:
            end_dt = start_dt + timedelta(minutes=5)
        mt5.symbol_select(broker, True)
        rows = mt5.copy_rates_range(broker, tf, start_dt, end_dt)
        if rows is None:
            code, message = mt5.last_error()
            raise Mt5Error("copy_rates_range failed for %s: %s" % (broker, message), "rates_failed", {"code": code})
        out = []
        for row in rows:
            out.append({
                "time": _iso(int(row["time"])),
                "open": float(row["open"]),
                "high": float(row["high"]),
                "low": float(row["low"]),
                "close": float(row["close"]),
                "tickVolume": float(row["tick_volume"]),
                "spread": float(row["spread"]),
            })
        return out

    def history_order_details(self, credentials: Dict[str, Any], tickets: Any = None, since: Any = None) -> Dict[int, Dict[str, Any]]:
        self._ensure(credentials)
        if self.dry_run or mt5 is None:
            return {}
        wanted = set()
        for value in tickets or []:
            try:
                wanted.add(int(value))
            except (TypeError, ValueError):
                continue
        since_dt = _parse_time(since)
        if since_dt is not None and since_dt.tzinfo is None:
            since_dt = since_dt.replace(tzinfo=timezone.utc)
        now = datetime.now(timezone.utc)
        frm = (since_dt - timedelta(days=3)) if since_dt else (now - timedelta(days=30))
        rows = mt5.history_orders_get(frm, now)
        if rows is None:
            code, message = mt5.last_error()
            raise Mt5Error("history_orders_get failed: %s" % message, "mt5_history_failed", {"code": code})
        out: Dict[int, Dict[str, Any]] = {}
        for order in rows:
            d = order._asdict()
            position_id = int(d.get("position_id") or 0)
            if not position_id or (wanted and position_id not in wanted):
                continue
            sl = float(d.get("sl") or 0)
            tp = float(d.get("tp") or 0)
            if not sl and not tp:
                continue
            stamp = int(d.get("time_done") or d.get("time_setup") or 0)
            current = out.get(position_id)
            if current and int(current.get("stamp") or 0) > stamp:
                continue
            opened = int(d.get("time_setup") or 0)
            out[position_id] = {
                "stopLoss": _num(sl, 5) if sl else None,
                "takeProfit": _num(tp, 5) if tp else None,
                "openedAt": _iso(opened) if opened else None,
                "stamp": stamp,
            }
        return out

    def spec(self, credentials: Dict[str, Any], symbol: str) -> Dict[str, Any]:
        self._ensure(credentials)
        if self.dry_run or mt5 is None:
            return {
                "symbol": symbol, "digits": 5, "point": 0.00001,
                "tickSize": 0.00001, "tickValue": 1.0, "contractSize": 100000.0,
                "volumeMin": 0.01, "volumeMax": 100.0, "volumeStep": 0.01,
                "stopsLevel": 0, "freezeLevel": 0,
            }
        broker = self._resolve(symbol)
        info = mt5.symbol_info(broker)
        if info is None:
            raise Mt5Error("Symbol not found: %s" % broker, "symbol_not_found")
        d = info._asdict()
        return {
            "symbol": broker,
            "digits": int(d.get("digits") or 5),
            "point": float(d.get("point") or 0.00001),
            "tickSize": float(d.get("trade_tick_size") or d.get("point") or 0.00001),
            "tickValue": float(d.get("trade_tick_value") or 1.0),
            "contractSize": float(d.get("trade_contract_size") or 100000.0),
            "volumeMin": float(d.get("volume_min") or 0.01),
            "volumeMax": float(d.get("volume_max") or 100.0),
            "volumeStep": float(d.get("volume_step") or 0.01),
            "stopsLevel": int(d.get("trade_stops_level") or 0),
            "freezeLevel": int(d.get("trade_freeze_level") or 0),
            "requestedSymbol": symbol, "resolvedSymbol": broker,
            "description": d.get("description"), "currencyBase": d.get("currency_base"),
            "currencyProfit": d.get("currency_profit"), "currencyMargin": d.get("currency_margin"),
            "accountCurrency": self._account_currency(),
            "isCent": _is_cent_currency(self._account_currency()) or _is_cent_name(broker),
            "currencyScale": currency_scale(self._account_currency(), broker, d.get("currency_profit")),
            "tradeMode": d.get("trade_mode"),
        }

    def deal_result(self, credentials: Dict[str, Any], ticket: Any) -> Dict[str, Any]:
        self._ensure(credentials)
        if self.dry_run or mt5 is None:
            return {"ticket": ticket, "profit": 0.0, "deals": 0}
        rows = []
        try:
            rows = mt5.history_deals_get(position=int(ticket)) or []
        except TypeError:
            now = datetime.now(timezone.utc)
            rows = [d for d in (mt5.history_deals_get(now - timedelta(days=30), now) or [])
                    if int(getattr(d, "position_id", 0) or 0) == int(ticket)]
        profit = 0.0
        for d in rows:
            try:
                profit += float(d.profit) + float(d.commission) + float(d.swap)
            except Exception:
                continue
        entries = [d for d in rows if int(getattr(d, "entry", -1) if getattr(d, "entry", None) is not None else -1) == 0]
        exits = [d for d in rows if int(getattr(d, "entry", -1) if getattr(d, "entry", None) is not None else -1) in (1, 3)]
        entry = min(entries, key=lambda d: int(getattr(d, "time", 0) or 0)) if entries else None
        exit_deal = max(exits, key=lambda d: int(getattr(d, "time", 0) or 0)) if exits else None
        return {
            "ticket": ticket,
            "profit": round(profit, 2),
            "deals": len(rows),
            "openPrice": _num(getattr(entry, "price", None), 5) if entry is not None else None,
            "closePrice": _num(getattr(exit_deal, "price", None), 5) if exit_deal is not None else None,
            "openedAt": _iso(int(getattr(entry, "time", 0) or 0)) if entry is not None and int(getattr(entry, "time", 0) or 0) else None,
            "closedAt": _iso(int(getattr(exit_deal, "time", 0) or 0)) if exit_deal is not None and int(getattr(exit_deal, "time", 0) or 0) else None,
        }

    # ---------------------------------------------------------------- writes
    def open_position(self, credentials: Dict[str, Any], payload: Dict[str, Any]) -> Dict[str, Any]:
        self._ensure(credentials)
        if self.dry_run:
            return {"order": {"ticket": 1, "status": "dry-run"}, "mode": "dry-run"}
        symbol = str(payload.get("symbol") or "").upper()
        side = str(payload.get("side") or "").lower()
        volume = float(payload.get("volume") or 0)
        if not symbol or side not in ("buy", "sell") or volume <= 0:
            raise Mt5Error("symbol, side and volume are required", "invalid_order")
        symbol = self._resolve(symbol)
        volume = normalize_volume(volume, mt5.symbol_info(symbol))
        tick = self._tick(symbol)
        if tick is None or not tick.ask:
            raise Mt5Error("No tick for %s" % symbol, "symbol_unavailable")
        price = tick.ask if side == "buy" else tick.bid
        sl_in = float(payload.get("stopLoss") or payload.get("sl") or 0)
        tp_in = float(payload.get("takeProfit") or payload.get("tp") or 0)
        sl, tp = self._fit_stops(symbol, side, float(price), sl_in, tp_in, float(tick.bid or 0), float(tick.ask or 0))
        request = {
            "action": mt5.TRADE_ACTION_DEAL,
            "symbol": symbol,
            "volume": volume,
            "type": mt5.ORDER_TYPE_BUY if side == "buy" else mt5.ORDER_TYPE_SELL,
            "price": float(price),
            "sl": sl,
            "tp": tp,
            "deviation": int(payload.get("deviation") or DEFAULT_DEVIATION),
            "magic": int(payload.get("magic") or 0),
            "comment": str(payload.get("comment") or "mt5-bridge")[:31],
            "type_time": mt5.ORDER_TIME_GTC,
        }
        try:
            result = self._send(request, credentials)
        except Mt5Error as e:
            # Broker minimum stop distance is not always exposed in trade_stops_level.
            # A rejected stop must never block a live entry: fall back to an unstoppered
            # market order and let the engine manage SL/TP virtually.
            details = e.details if isinstance(getattr(e, "details", None), dict) else {}
            retcode = int(details.get("retcode") or 0)
            text = str(e).lower()
            stop_rejected = retcode in (10016, 10017) or "invalid stops" in text or "invalid stop" in text
            if not stop_rejected or (sl == 0 and tp == 0):
                raise
            request["sl"] = 0.0
            request["tp"] = 0.0
            request["comment"] = str(payload.get("comment") or "mt5-bridge")[:31]
            result = self._send(request, credentials)
            sl = 0.0
            tp = 0.0
        out = self._order_result(result, symbol, side, volume, price)
        out["requestedStops"] = {"sl": sl_in, "tp": tp_in}
        out["appliedStops"] = {"sl": sl, "tp": tp}
        return {"order": out, "mode": "live"}

    def _fit_stops(self, symbol: str, side: str, price: float, sl: float, tp: float, bid: float, ask: float) -> tuple:
        """Clamp SL/TP to the broker's minimum stop distance and reject wrong-side values."""
        if price <= 0:
            return 0.0, 0.0
        try:
            info = mt5.symbol_info(symbol)
        except Exception:
            info = None
        digits = 5
        point = 0.00001
        stops_level = 0
        freeze_level = 0
        if info is not None:
            d = info._asdict()
            digits = int(d.get("digits") or 5)
            point = float(d.get("point") or 0.00001)
            stops_level = int(d.get("trade_stops_level") or 0)
            freeze_level = int(d.get("trade_freeze_level") or 0)
        spread = abs(float(ask or 0) - float(bid or 0))
        # Many brokers enforce a spread-relative buffer even when stops_level reports 0.
        min_dist = max(abs(stops_level) * point, abs(freeze_level) * point, spread * 2.0, point * 2.0)
        out_sl, out_tp = 0.0, 0.0
        if sl > 0:
            if side == "buy":
                if sl >= price - min_dist:
                    if sl >= price:
                        sl = price - min_dist
                    sl = min(sl, price - min_dist)
                out_sl = round(sl, digits)
            else:
                if sl <= price + min_dist:
                    if sl <= price:
                        sl = price + min_dist
                    sl = max(sl, price + min_dist)
                out_sl = round(sl, digits)
        if tp > 0:
            if side == "buy":
                if tp <= price + min_dist:
                    tp = 0.0
                out_tp = round(tp, digits) if tp > 0 else 0.0
            else:
                if tp >= price - min_dist:
                    tp = 0.0
                out_tp = round(tp, digits) if tp > 0 else 0.0
        return out_sl, out_tp

    def close_position(self, credentials: Dict[str, Any], payload: Dict[str, Any]) -> Dict[str, Any]:
        self._ensure(credentials)
        if self.dry_run:
            return {"deal": {"status": "dry-run"}, "mode": "dry-run"}
        ticket = int(payload.get("ticket"))
        rows = mt5.positions_get(ticket=ticket) or []
        if not rows:
            raise Mt5Error("Position %s not found" % ticket, "position_not_found")
        pos = rows[0]
        volume = float(payload.get("volume") or pos.volume)
        if volume > pos.volume + 1e-9:
            raise Mt5Error("Close volume exceeds open volume", "invalid_volume")
        tick = self._tick(pos.symbol)
        if tick is None:
            raise Mt5Error("No tick for %s" % pos.symbol, "symbol_unavailable")
        is_buy = pos.type == mt5.ORDER_TYPE_BUY
        request = {
            "action": mt5.TRADE_ACTION_DEAL,
            "symbol": pos.symbol,
            "volume": volume,
            "type": mt5.ORDER_TYPE_SELL if is_buy else mt5.ORDER_TYPE_BUY,
            "position": ticket,
            "price": float(tick.bid if is_buy else tick.ask),
            "deviation": DEFAULT_DEVIATION,
            "magic": pos.magic,
            "comment": str(payload.get("comment") or "mt5-bridge close")[:26],
            "type_time": mt5.ORDER_TIME_GTC,
        }
        result = self._send(request, credentials)
        return {
            "deal": {
                "ticket": ticket,
                "symbol": pos.symbol,
                "volume": volume,
                "closePrice": float(request["price"]),
                "profit": _num(pos.profit),
                "retcode": result.retcode,
                "order": result.order,
            },
            "mode": "live",
        }

    def modify_position(self, credentials: Dict[str, Any], payload: Dict[str, Any]) -> Dict[str, Any]:
        self._ensure(credentials)
        if self.dry_run:
            return {"position": {"status": "dry-run"}, "mode": "dry-run"}
        ticket = int(payload.get("ticket"))
        rows = mt5.positions_get(ticket=ticket) or []
        pos = rows[0]._asdict() if rows else {}
        symbol = pos.get("symbol") or payload.get("symbol")
        side = "buy" if int(pos.get("type") or 0) == getattr(mt5, "POSITION_TYPE_BUY", 0) else "sell"
        tick = self._tick(symbol) if symbol else None
        price = float(payload.get("price") or (getattr(tick, "bid", 0) if side == "buy" else getattr(tick, "ask", 0)) or 0)
        cur_sl = float(pos.get("sl") or 0)
        cur_tp = float(pos.get("tp") or 0)
        want_sl = float(payload.get("stopLoss") or payload.get("sl") or 0)
        want_tp = float(payload.get("takeProfit") or payload.get("tp") or 0)
        if price > 0 and symbol:
            try:
                fit_sl, fit_tp = self._fit_stops(
                    symbol, side, price, want_sl, want_tp,
                    float(getattr(tick, "bid", 0) or 0), float(getattr(tick, "ask", 0) or 0),
                )
            except Exception:
                fit_sl, fit_tp = want_sl, want_tp
            # Keep the existing stop when the broker would reject the requested one.
            if want_sl > 0 and fit_sl == 0:
                fit_sl = cur_sl
            if want_tp > 0 and fit_tp == 0:
                fit_tp = cur_tp
            want_sl, want_tp = fit_sl, fit_tp
        request = {
            "action": mt5.TRADE_ACTION_SLTP,
            "position": ticket,
            "sl": want_sl,
            "tp": want_tp,
        }
        if symbol:
            request["symbol"] = symbol
        try:
            result = self._send(request, credentials)
        except Mt5Error as e:
            retcode = int((e.details or {}).get("retcode") or 0) if isinstance(getattr(e, "details", None), dict) else 0
            if (retcode in (10016, 10017) or "invalid stops" in str(e).lower()) and (want_sl != cur_sl or want_tp != cur_tp):
                # Broker refused the move; keep the prior stops rather than erroring out.
                return {
                    "position": {
                        "ticket": ticket,
                        "stopLoss": _num(cur_sl, 5) or None,
                        "takeProfit": _num(cur_tp, 5) or None,
                        "retcode": retcode,
                        "kept": True,
                    },
                    "mode": "live",
                }
            raise
        rows = mt5.positions_get(ticket=ticket) or []
        pos = rows[0]._asdict() if rows else {}
        return {
            "position": {
                "ticket": ticket,
                "stopLoss": _num(pos.get("sl"), 5) or None,
                "takeProfit": _num(pos.get("tp"), 5) or None,
                "retcode": result.retcode,
            },
            "mode": "live",
        }

    def place_order(self, credentials: Dict[str, Any], payload: Dict[str, Any]) -> Dict[str, Any]:
        self._ensure(credentials)
        if self.dry_run:
            return {"order": {"ticket": 1, "status": "dry-run"}, "mode": "dry-run"}
        symbol = self._resolve(str(payload.get("symbol") or ""))
        side = str(payload.get("side") or "").lower()
        kind = str(payload.get("type") or "limit").lower()
        volume = float(payload.get("volume") or 0)
        price = float(payload.get("price") or 0)
        if not symbol or side not in ("buy", "sell") or volume <= 0 or price <= 0:
            raise Mt5Error("symbol, side, volume and price are required", "invalid_order")
        mt5.symbol_select(symbol, True)
        if kind == "limit":
            otype = mt5.ORDER_TYPE_BUY_LIMIT if side == "buy" else mt5.ORDER_TYPE_SELL_LIMIT
        else:
            otype = mt5.ORDER_TYPE_BUY_STOP if side == "buy" else mt5.ORDER_TYPE_SELL_STOP
        request = {
            "action": mt5.TRADE_ACTION_PENDING,
            "symbol": symbol,
            "volume": volume,
            "type": otype,
            "price": price,
            "sl": float(payload.get("stopLoss") or payload.get("sl") or 0),
            "tp": float(payload.get("takeProfit") or payload.get("tp") or 0),
            "deviation": DEFAULT_DEVIATION,
            "magic": int(payload.get("magic") or 0),
            "comment": str(payload.get("comment") or "mt5-bridge")[:31],
            "type_time": mt5.ORDER_TIME_GTC,
        }
        result = self._send(request, credentials)
        return {"order": self._order_result(result, symbol, side, volume, price, kind), "mode": "live"}

    def cancel_order(self, credentials: Dict[str, Any], payload: Dict[str, Any]) -> Dict[str, Any]:
        self._ensure(credentials)
        if self.dry_run:
            return {"ticket": payload.get("ticket"), "status": "dry-run"}
        ticket = int(payload.get("ticket"))
        result = self._send({"action": mt5.TRADE_ACTION_REMOVE, "order": ticket})
        return {"ticket": ticket, "status": "cancelled", "retcode": result.retcode, "mode": "live"}

    def close_all(self, credentials: Dict[str, Any]) -> Dict[str, Any]:
        self._ensure(credentials)
        if self.dry_run:
            return {"closed": [], "count": 0, "mode": "dry-run"}
        closed = []
        for pos in mt5.positions_get() or []:
            try:
                result = self.close_position(
                    credentials, {"ticket": pos.ticket, "volume": pos.volume}
                )
                closed.append(result["deal"])
            except Exception as e:
                closed.append({"ticket": pos.ticket, "error": str(e)})
        return {"closed": closed, "count": len(closed), "mode": "live"}

    def status(self, credentials: Dict[str, Any]) -> Dict[str, Any]:
        self._ensure(credentials)
        info = self.account(credentials)
        return {
            "connected": True,
            "mode": "dry-run" if self.dry_run else "live",
            "login": info.get("login"),
            "server": info.get("server"),
            "agent": os.environ.get("MT5_WORKER_ID", "github-actions"),
            "terminal": self._terminal_info(),
            "latencyMs": 1,
            "lastError": None,
        }

    def snapshot(self, credentials: Dict[str, Any]) -> Dict[str, Any]:
        info = self.account(credentials)
        positions = self.positions(credentials)
        orders = self.orders(credentials)
        watch = list(dict.fromkeys(WATCHLIST + [p["symbol"] for p in positions if p.get("symbol")]))
        prices = self.prices(credentials, watch)
        status = {
            "connected": True,
            "mode": "dry-run" if self.dry_run else "live",
            "login": info.get("login"),
            "server": info.get("server"),
            "agent": os.environ.get("MT5_WORKER_ID", "github-actions"),
            "terminal": self._terminal_info(),
            "latencyMs": 1,
            "lastError": None,
        }
        return {
            "info": info,
            "positions": positions,
            "orders": orders,
            "prices": prices.get("prices", []),
            "status": status,
            "watchlist": watch,
        }

    # ---------------------------------------------------------------- helpers
    def _write_start_ini(self, credentials: Dict[str, Any]) -> str:
        path = os.path.join(os.path.dirname(TERMINAL_PATH), "config", "start.ini")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        body = "\n".join(
            [
                "[Common]",
                "Login=%s" % credentials.get("login"),
                "Password=%s" % credentials.get("password"),
                "Server=%s" % credentials.get("server"),
                "KeepPrivate=1",
                "CertInstall=0",
                "NewsEnable=0",
                "ProxyEnable=0",
                "",
                "[Experts]",
                "AllowLiveTrading=1",
                "AllowDllImport=1",
                "Enabled=1",
                "Account=0",
                "",
                "[StartUp]",
                "",
                "",
            ]
        )
        with open(path, "w", encoding="utf-16") as fh:
            fh.write(body)
        return path

    def _restart_with_experts(self, credentials: Dict[str, Any]) -> bool:
        try:
            mt5.shutdown()
        except Exception:
            pass
        try:
            subprocess.run(
                ["taskkill", "/F", "/IM", "terminal64.exe"],
                capture_output=True,
                text=True,
                timeout=25,
            )
        except Exception:
            pass
        time.sleep(3)
        try:
            ini = self._write_start_ini(credentials)
            subprocess.Popen(
                [TERMINAL_PATH, "/portable", "/config:" + ini],
                cwd=os.path.dirname(TERMINAL_PATH),
                close_fds=True,
            )
        except Exception:
            return False
        deadline = time.time() + 60
        while time.time() < deadline:
            time.sleep(3)
            try:
                if mt5.initialize(path=TERMINAL_PATH, timeout=15000, portable=True):
                    ai = mt5.account_info()
                    ti = mt5.terminal_info()
                    if self._identity_ok(credentials) and ti is not None and bool(getattr(ti, "trade_allowed", False)):
                        return True
                    mt5.shutdown()
            except Exception:
                pass
        try:
            mt5.shutdown()
        except Exception:
            pass
        return False

    def _account_currency(self) -> str:
        try:
            ai = mt5.account_info() if mt5 is not None else None
            return str(getattr(ai, "currency", "") or "") if ai else ""
        except Exception:
            return ""

    def _resolve(self, symbol: str) -> str:
        name = str(symbol or "").strip()
        if not name:
            raise Mt5Error("Symbol is required", "symbol_not_found")
        if mt5 is None:
            return name
        cache_key = name.upper()
        cached = self._symbol_cache.get(cache_key)
        if cached and time.time() - cached[1] < 300:
            return cached[0]
        rows = self._symbol_rows()
        result = resolve_from_rows(name, rows, self._account_currency())
        if result["name"]:
            resolved = result["name"]
            try: mt5.symbol_select(resolved, True)
            except Exception: pass
            self._symbol_cache[cache_key] = (resolved, time.time())
            return resolved
        # Probe alias+suffix variants directly (symbols_get may omit hidden groups)
        aliases = _SYMBOL_ALIASES.get(_norm_symbol(name), [name])
        probed = []
        for alias in aliases:
            variants = [alias] + [alias + suf for suf in _SYMBOL_SUFFIXES if suf != ".view"] + [pre + alias for pre in _SYMBOL_PREFIXES]
            for variant in variants:
                for cand in {variant, variant.upper(), variant.lower()}:
                    try: info = mt5.symbol_info(cand)
                    except Exception: info = None
                    if info is not None:
                        probed.append(info)
            if probed:
                break
        if probed:
            result = resolve_from_rows(name, probed, self._account_currency())
            if result["name"]:
                resolved = result["name"]
                try: mt5.symbol_select(resolved, True)
                except Exception: pass
                self._symbol_cache[cache_key] = (resolved, time.time())
                self._symbol_rows_cache = None
                return resolved
        candidates = result.get("candidates") or []
        hint = (" Similar symbols on this account: " + ", ".join(candidates[:10]) + ".") if candidates else " No similar tradable symbol exists on this account/server — check the pair is offered for this account type (demo/real/cent) in MT5 Market Watch > Show All."
        raise Mt5Error("Symbol not found: %s.%s" % (name, hint), "symbol_not_found", {"requested": name, "candidates": candidates, "accountCurrency": self._account_currency()})

    def _symbol_rows(self):
        now = time.time()
        if self._symbol_rows_cache is not None and now - self._symbol_rows_at < 300:
            return self._symbol_rows_cache
        rows_by_name = {}
        # symbols_get() alone can miss hidden groups on some brokers; merge groups.
        for group in (None, "*", "*BTC*", "*XAU*", "*GOLD*", "*BITCOIN*"):
            try:
                rows = mt5.symbols_get(group=group) if group else mt5.symbols_get()
            except TypeError:
                try: rows = mt5.symbols_get()
                except Exception: rows = []
            except Exception:
                rows = []
            for r in rows or []:
                n = str(getattr(r, "name", "") or (_row_dict(r).get("name") or ""))
                if n: rows_by_name[n] = r
            if group is None and len(rows_by_name) > 20:
                # still query BTC/XAU groups below to catch hidden crypto/metals
                continue
        rows = list(rows_by_name.values())
        self._symbol_rows_cache = rows
        self._symbol_rows_at = now
        return rows

    def _tick(self, symbol: str):
        mt5.symbol_select(symbol, True)
        tick = None
        for _ in range(10):
            tick = mt5.symbol_info_tick(symbol)
            if tick is not None and tick.bid and tick.ask:
                return tick
            time.sleep(0.5)
        return tick

    def _send(self, request: Dict[str, Any], credentials: Dict[str, Any] = None):
        if credentials is not None:
            self._verify_identity(credentials)  # strict login+server immediately before any order
        last = None
        fillings = (mt5.ORDER_FILLING_IOC, mt5.ORDER_FILLING_FOK, mt5.ORDER_FILLING_RETURN) if request.get("action") in (mt5.TRADE_ACTION_DEAL, mt5.TRADE_ACTION_PENDING) else (None,)
        for filling in fillings:
            if filling is not None:
                request["type_filling"] = filling
            last = mt5.order_send(request)
            if last is None:
                continue
            if last.retcode == mt5.TRADE_RETCODE_DONE:
                return last
            if last.retcode != 10030:
                break
        if last is None:
            code, message = mt5.last_error()
            raise Mt5Error("order_send failed: %s" % message, "order_failed", {"code": code})
        if last.retcode != mt5.TRADE_RETCODE_DONE:
            raise Mt5Error(
                "order rejected: %s" % (last.comment or last.retcode),
                "order_rejected",
                {"retcode": last.retcode, "comment": last.comment},
            )
        return last

    def _order_result(self, result, symbol, side, volume, price, kind="market") -> Dict[str, Any]:
        return {
            "ticket": result.order or result.deal,
            "symbol": symbol,
            "side": side,
            "type": kind,
            "volume": volume,
            "price": price,
            "status": "filled" if kind == "market" else "placed",
            "retcode": result.retcode,
            "deal": result.deal,
            "order": result.order,
            "comment": result.comment,
        }

    def _dry_account(self, credentials: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "login": str(credentials.get("login")),
            "server": credentials.get("server"),
            "name": "Dry run",
            "currency": "USD",
            "balance": 10000.0,
            "credit": 0.0,
            "equity": 10000.0,
            "margin": 0.0,
            "freeMargin": 10000.0,
            "marginLevel": None,
            "leverage": 500,
            "profit": 0.0,
            "openPositions": 0,
            "pendingOrders": 0,
            "mode": "dry-run",
        }


def _parse_time(value: Any) -> Optional[datetime]:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value
    if isinstance(value, (int, float)):
        try:
            return datetime.fromtimestamp(float(value), tz=timezone.utc)
        except Exception:
            return None
    try:
        text = str(value).replace("Z", "+00:00")
        return datetime.fromisoformat(text)
    except Exception:
        return None
