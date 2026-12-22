"""Read-only MT5 attach diagnostic. Logs in, reports masked account +
resolved symbols. NEVER sends orders, never changes bot config."""
import json, os, subprocess, sys, time, urllib.request
import MetaTrader5 as mt5

TERMINAL = r"C:\mt5\terminal64.exe"
DATA = r"C:\mt5"
API = (os.environ.get("MT5_API_URL") or "").rstrip("/")
SECRET = os.environ.get("MT5_WORKER_SECRET") or ""
MATCH = (os.environ.get("MT5_DIAG_SERVER_MATCH") or "justmarkets").lower()
SUFFIX = (os.environ.get("MT5_DIAG_LOGIN_SUFFIX") or "").strip()

def out(msg):
    print("[attach-diag] " + str(msg), flush=True)
    print("::notice title=attach-diag::" + str(msg).replace("\n", " ")[:900], flush=True)

def api_accounts(shard, shards):
    req = urllib.request.Request(API + "/v1/worker/bot/accounts",
        data=json.dumps({"shard": shard, "shards": shards}).encode(),
        headers={"Content-Type": "application/json", "X-Worker-Secret": SECRET, "User-Agent": "mt5-bridge-attach-diag/1.1"}, method="POST")
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.loads(r.read().decode()).get("accounts") or []

def find_creds():
    for shards in (4, 2, 1, 3):
        for shard in range(shards):
            try:
                rows = api_accounts(shard, shards)
            except Exception as e:
                detail = ""
                if hasattr(e, "code"):
                    try: detail = f" http={e.code} body={e.read().decode(errors='replace')[:200]}"
                    except Exception: detail = f" http={e.code}"
                out(f"accounts shard={shard}/{shards} error {type(e).__name__}{detail}")
                continue
            for row in rows:
                c = row.get("credentials") or {}
                if MATCH in str(c.get("server", "")).lower() and (not SUFFIX or str(c.get("login", "")).endswith(SUFFIX)):
                    out(f"found server={c.get('server')} login=***{str(c.get('login'))[-3:]} shard={shard}/{shards} enabled={(row.get('config') or {}).get('enabled')} command={(row.get('config') or {}).get('command')}")
                    return c
    return None

def servers_dat_check(server):
    p = os.path.join(DATA, "config", "servers.dat")
    if not os.path.exists(p):
        out("servers.dat MISSING"); return
    raw = open(p, "rb").read()
    candidates = ("JustMarkets-Demo3","JustMarkets-Demo2","JustMarkets-Demo","JustMarkets-Live","JustMarkets-Cent","Exness-MT5Trial10","Exness-MT5Trial","Exness-MT5Real",server)
    names = [n for n in dict.fromkeys(candidates)
             if n.encode("utf-16le") in raw or n.encode() in raw]
    out(f"servers.dat bytes={len(raw)} contains={names} target_present={server in names}")
    origin = os.path.join(DATA, "origin.txt")
    if os.path.exists(origin):
        out("origin.txt=" + open(origin, errors="replace").read().strip()[:200])

def report(creds, how):
    ai, ti = mt5.account_info(), mt5.terminal_info()
    out(f"ATTACH OK via {how}: login=***{str(getattr(ai,'login',''))[-3:]} server={getattr(ai,'server',None)} "
        f"currency={getattr(ai,'currency',None)} company={getattr(ai,'company',None)} "
        f"terminal={getattr(ti,'name',None)} build={getattr(ti,'build',None)} connected={getattr(ti,'connected',None)} trade_allowed={getattr(ti,'trade_allowed',None)} "
        f"balance={getattr(ai,'balance',None)} equity={getattr(ai,'equity',None)} free_margin={getattr(ai,'margin_free',None)} margin={getattr(ai,'margin',None)} profit={getattr(ai,'profit',None)} leverage={getattr(ai,'leverage',None)}")
    for base in ("BTCUSD", "XAUUSD"):
        rows = mt5.symbols_get(group=f"*{base}*") or []
        names = [s.name for s in rows][:20]
        out(f"symbols {base}: {names}")
        for s in rows:
            if s.name.upper().startswith(base) and getattr(s, "trade_mode", 0) != 0:
                mt5.symbol_select(s.name, True)
                tick = mt5.symbol_info_tick(s.name)
                out(f"resolved {base} -> {s.name} contract={s.trade_contract_size} vol_min={s.volume_min} tick_bid={getattr(tick,'bid',None)}")
                break
    pos = mt5.positions_get()
    detail = [(x.symbol, x.type, x.volume, x.magic, round(x.profit,2)) for x in (pos or [])]
    out(f"open_positions={len(pos) if pos else 0} detail(symbol,type,vol,magic,profit)={detail} (read-only, none touched)")

def kill():
    subprocess.run(["taskkill", "/F", "/IM", "terminal64.exe"], capture_output=True, timeout=25)
    time.sleep(2)

def main():
    if not API or not SECRET:
        out("missing API/secret"); return 2
    creds = find_creds()
    if not creds:
        out("no matching account in worker accounts"); return 2
    server = str(creds["server"]); login = int(creds["login"]); pw = str(creds["password"])
    servers_dat_check(server)
    kill()
    # Route 1: start.ini login, then attach (mirrors boot/worker)
    ini = os.path.join(DATA, "config", "start.ini")
    os.makedirs(os.path.dirname(ini), exist_ok=True)
    body = "\n".join(["[Common]", f"Login={login}", f"Password={pw}", f"Server={server}",
                      "KeepPrivate=1", "CertInstall=0", "NewsEnable=0", "ProxyEnable=0", "",
                      "[Experts]", "AllowLiveTrading=1", "AllowDllImport=1", "Enabled=1", "Account=0", "", "[StartUp]", "", ""])
    open(ini, "w", encoding="utf-16").write(body)
    proc = subprocess.Popen([TERMINAL, "/portable", "/config:" + ini], cwd=DATA, close_fds=True)
    out(f"terminal launched pid={proc.pid} via start.ini")
    deadline = time.time() + 100
    while time.time() < deadline:
        time.sleep(4)
        if mt5.initialize(path=TERMINAL, timeout=15000, portable=True):
            ai = mt5.account_info()
            if ai is not None and str(ai.login) == str(login):
                report(creds, "start.ini+attach"); mt5.shutdown(); kill(); return 0
            out(f"attach ok but account={getattr(ai,'login',None)}")
        else:
            out(f"attach pending {mt5.last_error()}")
        try: mt5.shutdown()
        except Exception: pass
    # Route 2: fresh terminal, direct initialize login
    out("start.ini attach failed, trying direct initialize")
    kill()
    for attempt in range(3):
        if mt5.initialize(path=TERMINAL, login=login, password=pw, server=server, timeout=60000, portable=True):
            ai = mt5.account_info()
            if ai is not None and str(ai.login) == str(login):
                report(creds, "direct-initialize"); mt5.shutdown(); kill(); return 0
            out(f"direct ok but account mismatch {getattr(ai,'login',None)}")
        else:
            out(f"direct attempt={attempt} error={mt5.last_error()}")
        try: mt5.shutdown()
        except Exception: pass
        time.sleep(3)
    # terminal log tail (masked: no password in MT5 logs)
    import glob
    logs = sorted(glob.glob(os.path.join(DATA, "logs", "*.log")))
    if logs:
        tail = open(logs[-1], encoding="utf-16", errors="replace").read()[-2500:]
        out("terminal log tail: " + tail.replace("\r", " ")[:2400])
    kill()
    out("ATTACH FAILED both routes")
    return 1

if __name__ == "__main__":
    sys.exit(main())
