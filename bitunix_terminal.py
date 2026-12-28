#!/usr/bin/env python3
"""
Bitunix Positions Terminal — локальный дашборд открытых фьючерсных позиций.

Запуск:
    python3 bitunix_terminal.py            # откроется http://127.0.0.1:8765
    python3 bitunix_terminal.py --demo     # демо-данные без ключей

Ключи можно:
  1) ввести в окне терминала (хранятся только в памяти процесса), или
  2) положить в файл .env рядом со скриптом:
        BITUNIX_API_KEY=...
        BITUNIX_SECRET_KEY=...
  3) или задать переменными окружения с теми же именами.

Нужен только Python 3.8+, сторонние пакеты не нужны.
Используй API-ключ ТОЛЬКО С ПРАВОМ ЧТЕНИЯ (без торговли и вывода).
"""
import hashlib
import hmac
import json
import os
import random
import secrets
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

BASE = "https://fapi.bitunix.com"
BINANCE = "https://fapi.binance.com"
BN_PREFIXES = ("/fapi/v1/", "/futures/data/")
BN_CACHE = {}  # url -> (ts, status, body); короткий кэш, чтобы не долбить Binance одинаковыми запросами
BN_LOCK = threading.Lock()
BN_RATE = [0.0, 0]
DEMO = "--demo" in sys.argv
HERE = os.path.dirname(os.path.abspath(__file__))


def squeeze_page():
    # читаем при каждом запросе: после git pull правки видны и без рестарта
    try:
        with open(os.path.join(HERE, "squeeze.html"), encoding="utf-8") as fh:
            return fh.read()
    except OSError:
        return "<!DOCTYPE html><p>squeeze.html не найден рядом со скриптом</p>"


PUMP_DIRS = (os.environ.get("PUMP_HOME"), "/var/lib/pumpcard", "/root/.gridbot/pumpcard")
BY_CACHE, BY_LOCK = {}, threading.Lock()


def pump_home():
    for d in PUMP_DIRS:
        if d and os.path.isdir(d):
            return d
    return None


def bybit(path, params, ttl):
    """Публичный API Bybit с кэшем (для статистики карточек pumpcard)."""
    url = "https://api.bybit.com/v5/market/" + path + "?" + urllib.parse.urlencode(params)
    now = time.time()
    with BY_LOCK:
        hit = BY_CACHE.get(url)
        if hit and now - hit[0] < ttl:
            return hit[1]
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "squeeze-terminal"}), timeout=10) as r:
            j = json.loads(r.read())
        res = j.get("result") if j.get("retCode") == 0 else None
    except Exception:
        res = None
    with BY_LOCK:
        if len(BY_CACHE) > 3000:
            BY_CACHE.clear()
        BY_CACHE[url] = (now, res)
    return res


def pump_after(rec):
    """Что было после карточки: макс. рост/провал, цена сейчас, что задето первым — ближнее сопротивление или поддержка."""
    t, px = int(rec["t"]), float(rec["px"])
    start = (t // 900 + 1) * 900  # первая полная 15м свеча после сигнала — без подглядывания
    lv = rec.get("lv") or []
    r1 = min([p for k, p in lv if k == "R" and p > px], default=None)
    s1 = max([p for k, p in lv if k == "S" and p < px], default=None)
    out = dict(t=t, sym=rec["sym"], pct=rec.get("pct"), px=px, r1=r1, s1=s1, r1p=r1 and (r1 / px - 1) * 100,
               s1p=s1 and (s1 / px - 1) * 100, sent=rec.get("sent"), up=None, dn=None, now=None, first=None, first_h=None)
    if time.time() < start + 60:
        return out
    r = bybit("kline", {"category": "linear", "symbol": rec["sym"], "interval": "15", "start": start * 1000, "limit": 300}, 120)
    rows = sorted(r["list"], key=lambda y: int(y[0])) if r and r.get("list") else []
    if not rows:
        return out
    H = [float(y[2]) for y in rows]; L = [float(y[3]) for y in rows]
    out.update(up=(max(H) / px - 1) * 100, dn=(min(L) / px - 1) * 100, now=(float(rows[-1][4]) / px - 1) * 100)
    for y, h, l in zip(rows, H, L):
        hr, hs = r1 is not None and h >= r1, s1 is not None and l <= s1
        if hr or hs:
            out["first"] = "оба" if hr and hs else "R1" if hr else "S1"
            out["first_h"] = round((int(y[0]) // 1000 - t) / 3600, 1)
            break
    return out


def pumps_api():
    d = pump_home()
    path = d and os.path.join(d, "signals.jsonl")
    if not path or not os.path.exists(path):
        return {"ok": False, "why": "журнал бота карточек не найден (pumpcard ещё не ставился на этот сервер?)"}
    recs = []
    with open(path, encoding="utf-8") as fh:
        for line in fh.readlines()[-400:]:
            try:
                x = json.loads(line)
                if time.time() - x["t"] <= 7 * 86400:
                    recs.append(x)
            except Exception:
                pass
    recs = recs[-80:]
    import concurrent.futures as cf
    with cf.ThreadPoolExecutor(8) as ex:
        rows = list(ex.map(pump_after, recs))
    rows.sort(key=lambda x: -x["t"])
    return {"ok": True, "rows": rows, "ts": int(time.time() * 1000)}


def bt_report():
    d = pump_home()
    p = d and os.path.join(d, "bt_report.txt")
    if not p or not os.path.exists(p):
        return {"ok": False}
    with open(p, encoding="utf-8") as fh:
        return {"ok": True, "text": fh.read(), "mtime": int(os.path.getmtime(p) * 1000)}


CHARGE = {"ts": 0, "rows": [], "err": None, "prog": None, "model": None}


def charge_loop():
    """Фоновый сканер взвода: раз в ~10 минут проходит монеты Binance по лучшему набору из sqz_model.json."""
    try:
        import sqzmodel
    except Exception as e:
        CHARGE["err"] = "нет sqzmodel.py: %s" % e
        return
    while True:
        d = pump_home()
        model = None
        try:
            with open(os.path.join(d, "sqz_model.json"), encoding="utf-8") as fh:
                model = json.load(fh)
        except Exception:
            pass
        CHARGE["model"] = model
        dump = None
        try:
            with open(os.path.join(d, "dump_model.json"), encoding="utf-8") as fh:
                dump = json.load(fh)
        except Exception:
            pass
        CHARGE["dump"] = dump and {k: dump.get(k) for k in ("drop", "hz", "base", "made", "days", "coins", "test")}
        busy = lambda: bool(d) and os.path.exists(os.path.join(d, "sqz_bt.running"))
        try:
            rows = sqzmodel.scan(model, min_qv=float(os.environ.get("SQZ_SCAN_QV", "5e6")), log=lambda *a: None,
                                 progress=lambda n, t: CHARGE.__setitem__("prog", [n, t]), pause=busy, dump=dump)
            CHARGE.update(rows=rows, ts=int(time.time() * 1000), err=None, prog=None)
            time.sleep(120)
        except sqzmodel.Blocked as e:
            CHARGE.update(err=str(e), prog=None)
            time.sleep(1800)
        except Exception as e:
            CHARGE.update(err="ошибка сканера: %s" % e, prog=None)
            time.sleep(300)


JOB_SCRIPTS = {"pump_short_bt.py", "sqz_bt.py", "pumpcard_bt.py", "dump_bt.py"}  # только эти скрипты из jobs.json


def run_jobs():
    """Задания бэктестов из jobs.json в репо: каждое запускается один раз (отдельный процесс через systemd-run,
    переживает перезапуск терминала); отчёт по окончании приходит в Telegram (jobrun.py)."""
    here = os.path.dirname(os.path.abspath(__file__))
    d = pump_home() or "/var/lib/pumpcard"
    try:
        with open(os.path.join(here, "jobs.json"), encoding="utf-8") as fh:
            jobs = json.load(fh)
    except Exception:
        return
    done_p = os.path.join(d, "jobs_done.txt")
    try:
        done = set(open(done_p).read().split())
    except OSError:
        done = set()
    import re, subprocess
    for j in jobs:
        jid, script = str(j.get("id", "")), j.get("script")
        if not re.fullmatch(r"[a-z0-9-]{1,40}", jid) or jid in done or script not in JOB_SCRIPTS:
            continue
        args = [str(a) for a in j.get("args", []) if re.fullmatch(r"[-a-z0-9.]{1,20}", str(a))]
        report = j.get("report") if re.fullmatch(r"[a-z_]{1,30}\.txt", str(j.get("report", ""))) else "none.txt"
        cmd = ["systemd-run", "--unit=sqzjob-" + jid, "--collect", "--property=Nice=10", "/usr/bin/python3", "-u",
               os.path.join(here, "jobrun.py"), jid, script, report] + args
        try:
            subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            with open(done_p, "a") as fh:
                fh.write(jid + "\n")
            print("job started:", jid)
        except Exception as e:
            print("job failed to start:", jid, e)


def charged_api():
    m = CHARGE["model"] or {}
    if "conds" in m:  # старый формат — только лонг
        m = {"long": m, "days": m.get("days"), "coins": m.get("coins"), "made": m.get("made")}
    return {"ok": True, "ts": CHARGE["ts"], "err": CHARGE["err"], "prog": CHARGE["prog"], "rows": CHARGE["rows"],
            "total": len(CHARGE["rows"]), "model": m or None, "dump": CHARGE.get("dump")}


def text_file(name):
    d = pump_home()
    p = d and os.path.join(d, name)
    if not p or not os.path.exists(p):
        return {"ok": False}
    with open(p, encoding="utf-8") as fh:
        return {"ok": True, "text": fh.read(), "mtime": int(os.path.getmtime(p) * 1000)}


def binance_proxy(path, base=None, prefixes=None):
    """GET-прокси к публичному API Binance Futures (и Bybit /v5/market) — только чтение, без ключей."""
    if not path.startswith(prefixes or BN_PREFIXES) or ".." in path:
        return 400, b'{"error":"path not allowed"}'
    url = (base or BINANCE) + path
    now = time.time()
    with BN_LOCK:
        hit = BN_CACHE.get(url)
        if hit and now - hit[0] < 3:
            return hit[1], hit[2]
        if now - BN_RATE[0] >= 1:
            BN_RATE[:] = [now, 0]
        BN_RATE[1] += 1
        if BN_RATE[1] > 40:  # не больше 40 запросов к Binance в секунду с сервера на всех
            return 429, b'{"error":"busy"}'
    req = urllib.request.Request(url, headers={"User-Agent": "squeeze-terminal"})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            status, body = r.status, r.read()
    except urllib.error.HTTPError as e:
        status, body = e.code, e.read()
    except urllib.error.URLError as e:
        return 502, json.dumps({"error": str(e.reason)}).encode("utf-8")
    with BN_LOCK:
        if len(BN_CACHE) > 2000:
            BN_CACHE.clear()
        BN_CACHE[url] = (now, status, body)
    return status, body

KEYS = {"api": "", "secret": ""}
LOCK = threading.Lock()
SESSIONS = set()
# задаются в load_env()
HOST, PORT, PASSWORD, PUBLIC = "127.0.0.1", 8765, "", False


# ---------------------------------------------------------------- keys
def load_env():
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1)
                    os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))
    KEYS["api"] = os.environ.get("BITUNIX_API_KEY", "")
    KEYS["secret"] = os.environ.get("BITUNIX_SECRET_KEY", "")
    global HOST, PORT, PASSWORD, PUBLIC
    HOST = os.environ.get("BITUNIX_TERMINAL_HOST", "127.0.0.1")
    PORT = int(os.environ.get("BITUNIX_TERMINAL_PORT", "8765"))
    PASSWORD = os.environ.get("TERMINAL_PASSWORD", "")
    # публичный режим: без пароля, только просмотр, ключи только из настроек сервера
    PUBLIC = os.environ.get("TERMINAL_PUBLIC", "").lower() in ("1", "true", "yes")
    if PUBLIC:
        PASSWORD = ""
    if HOST not in ("127.0.0.1", "localhost") and not PASSWORD and not PUBLIC:
        sys.exit("Ошибка: терминал открыт наружу (BITUNIX_TERMINAL_HOST=%s), задай TERMINAL_PASSWORD или TERMINAL_PUBLIC=1." % HOST)


# ---------------------------------------------------------------- api
def sha256_hex(s):
    return hashlib.sha256(s.encode("utf-8")).hexdigest()


def request(path, params=None, signed=True, credentials=None):
    auth = credentials or KEYS
    params = {k: v for k, v in (params or {}).items() if v not in (None, "")}
    qs = urllib.parse.urlencode(params)
    url = BASE + path + ("?" + qs if qs else "")
    headers = {"Content-Type": "application/json", "language": "en-US"}
    if signed:
        nonce = secrets.token_hex(16)  # 32 символа
        ts = str(int(time.time() * 1000))
        query_sign = "".join(f"{k}{params[k]}" for k in sorted(params))
        digest = sha256_hex(nonce + ts + auth["api"] + query_sign + "")
        headers.update({
            "api-key": auth["api"],
            "nonce": nonce,
            "timestamp": ts,
            "sign": sha256_hex(digest + auth["secret"]),
        })
    req = urllib.request.Request(url, headers=headers, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            data = json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"HTTP {e.code} на {path}: {e.read().decode('utf-8', 'ignore')[:300]}")
    except urllib.error.URLError as e:
        raise RuntimeError(f"Нет связи с Bitunix: {e.reason}")
    if str(data.get("code")) != "0":
        raise RuntimeError(f"Bitunix {path}: code={data.get('code')} msg={data.get('msg')}")
    return data.get("data")


def f(x, default=0.0):
    try:
        return float(x)
    except (TypeError, ValueError):
        return default


FUND_CACHE = {}


def funding_rate(sym):
    """Текущий фандинг Bitunix по монете: ставка, следующая выплата, интервал. Кэш 60 с."""
    hit = FUND_CACHE.get(sym)
    if hit and time.time() - hit[0] < 60:
        return hit[1]
    try:
        d = request("/api/v1/futures/market/funding_rate", {"symbol": sym}, signed=False)
        d = d[0] if isinstance(d, list) and d else d
        # Bitunix отдаёт ставку в процентах (−0.253 = −0.253%), переводим в доли, как у Binance
        rate = f(d.get("fundingRate"), None) if d else None
        fr = {"rate": rate / 100 if rate is not None else None, "next": int(f(d.get("nextFundingTime"), 0)) or None,
              "interval": f(d.get("fundingInterval"), None)} if d else None
    except Exception:
        fr = hit[1] if hit else None
    FUND_CACHE[sym] = (time.time(), fr)
    return fr


def fetch_live(credentials=None):
    def private(*args):
        return request(*args, credentials=credentials)
    positions = private("/api/v1/futures/position/get_pending_positions", {"includeSubAccounts":"false"}) or []

    tpsl = []
    skip = 0
    while True:
        page = private("/api/v1/futures/tpsl/get_pending_orders", {"skip": skip, "limit": 100}) or []
        if isinstance(page, dict):  # на случай обёртки {"orderList": [...]}
            page = page.get("orderList") or page.get("list") or []
        tpsl.extend(page)
        if len(page) < 100 or skip > 1000:
            break
        skip += 100

    symbols = sorted({p.get("symbol") for p in positions if p.get("symbol")})
    tickers = {}
    if symbols:
        for t in request("/api/v1/futures/market/tickers", {"symbols": ",".join(symbols)}, signed=False) or []:
            tickers[t.get("symbol")] = t
        for sym in symbols:
            fr = funding_rate(sym)
            if fr:
                tickers.setdefault(sym, {"symbol": sym})["funding"] = fr

    account = None
    try:
        account = private("/api/v1/futures/account", {"marginCoin": "USDT"})
        if isinstance(account, list):
            account = account[0] if account else None
    except Exception:
        account = None  # баланс не критичен

    return positions, tpsl, tickers, account


def fetch_demo():
    """Тестовый счёт: кросс + изолированная, стороны как BUY/SELL (как бывает в реальном API)."""
    base = {"BTCUSDT": 98450.0, "ETHUSDT": 3842.0, "SOLUSDT": 221.4, "DOGEUSDT": 0.4123}
    tick = {s: {"symbol": s, "markPrice": str(p * (1 + random.uniform(-0.0015, 0.0015)))} for s, p in base.items()}
    nxt = (int(time.time()) // 14400 + 1) * 14400 * 1000
    for s, r in zip(base, (0.0001, -0.0018, 0.00005, -0.0004)):
        tick[s]["funding"] = {"rate": r, "next": nxt, "interval": 4 if r < -0.001 else 8}
    mk = lambda s: f(tick[s]["markPrice"])
    spec = [  # id, symbol, side(raw), qty, entry, lev, mode
        ("p1", "BTCUSDT", "BUY", 0.15, 96800.0, 10, "CROSS"),
        ("p2", "ETHUSDT", "SELL", 2.5, 3910.0, 5, "CROSS"),
        ("p3", "SOLUSDT", "BUY", 40, 226.0, 8, "CROSS"),
        ("p4", "DOGEUSDT", "LONG", 15000, 0.398, 3, "ISOLATION"),
        ("p5", "ETHUSDT", "SELL", 1.5, 3880.0, 5, "CROSS"),
        ("p6", "BTCUSDT", "SELL", 0.05, 99100.0, 10, "CROSS"),
    ]
    avail, frozen = 1850.0, 0.0
    positions, cross_upnl, cross_margin, mm = [], 0.0, 0.0, 0.0
    for pid, s, side, qty, entry, lev, mode in spec:
        sg = 1 if side in ("BUY", "LONG") else -1
        upnl = (mk(s) - entry) * qty * sg
        margin = entry * qty / lev
        positions.append({"positionId": pid, "symbol": s, "side": side, "qty": str(qty), "avgOpenPrice": str(entry),
                          "leverage": lev, "marginMode": mode, "positionMode": "ONE_WAY", "margin": str(margin),
                          "unrealizedPNL": str(upnl), "realizedPNL": "12.4", "fee": "-3.1", "funding": "-0.8",
                          "ctime": int(time.time() * 1000) - 3600_000 * (3 + len(positions) * 7)})
        if mode == "CROSS":
            cross_upnl += upnl; cross_margin += margin; mm += mk(s) * qty * 0.005
    buffer = avail + frozen + cross_margin + cross_upnl - mm
    for p in positions:
        s, qty = p["symbol"], f(p["qty"]); sg = 1 if p["side"] in ("BUY", "LONG") else -1
        if p["marginMode"] == "CROSS":
            p["liqPrice"] = str(mk(s) - sg * buffer / qty)
        else:
            p["liqPrice"] = str(f(p["avgOpenPrice"]) * (1 - sg * (1 / p["leverage"] - 0.005)))
        p["marginRate"] = str(mm / (avail + cross_margin + cross_upnl))
    tpsl = [
        {"id": "o1", "positionId": "p1", "symbol": "BTCUSDT", "slPrice": "95200", "tpPrice": "104000"},
        {"id": "o2", "positionId": "p2", "symbol": "ETHUSDT", "slPrice": "3990", "tpPrice": "3600"},
        {"id": "o3", "positionId": "p3", "symbol": "SOLUSDT", "tpPrice": "245"},
    ]
    account = {"marginCoin": "USDT", "available": str(avail), "frozen": str(frozen),
               "margin": str(sum(f(p["margin"]) for p in positions)),
               "crossUnrealizedPNL": str(cross_upnl), "isolationUnrealizedPNL": "0", "bonus": "0"}
    return positions, tpsl, tick, account


LONG_WORDS = {"LONG", "BUY", "1", "OPEN_LONG", "BUY_LONG"}
SHORT_WORDS = {"SHORT", "SELL", "2", "-1", "OPEN_SHORT", "SELL_SHORT"}


def detect_side(p, mark, entry, upnl, qty):
    """Направление позиции. Bitunix в разных режимах отдаёт LONG/SHORT или BUY/SELL,
    поэтому нормализуем и сверяем с фактом: PnL растёт вместе с ценой только у лонга."""
    raw = str(p.get("side") or p.get("positionSide") or "").strip().upper()
    side = "LONG" if raw in LONG_WORDS else "SHORT" if raw in SHORT_WORDS else None
    if qty < 0:
        side = "SHORT"
    inferred = None
    if mark and entry and qty and abs(mark - entry) / entry > 0.0005 and abs(upnl) > 1e-6:
        inferred = "LONG" if (mark - entry) * upnl > 0 else "SHORT"
    if side is None:
        side = inferred or "LONG"
    elif inferred and inferred != side:
        side = inferred  # API сказал одно, а PnL ведёт себя как другое — верим цифрам
    return side, raw


def funding_fields(fr, sign, notional):
    """Влияние фандинга на позицию: >0 — получаешь, <0 — платишь. Ставка > 0: лонги платят шортам."""
    if not fr or fr.get("rate") is None:
        return {"fund_rate": None}
    rate, iv = fr["rate"], fr.get("interval") or 8
    pay = -sign * rate * notional
    return {"fund_rate": rate, "fund_next": fr.get("next"), "fund_int": iv, "fund_pay": pay,
            "fund_day": pay * 24 / iv, "fund_against": pay < 0}


TIER_CACHE = {}
PORT_CACHE = (0, None)


def tiers(sym):
    ts, data = TIER_CACHE.get(sym, (0, None))
    if time.monotonic() - ts > 120 or not ts:
        try:
            data = request("/api/v1/futures/position/get_position_tiers", {"symbol": sym}, signed=False)
        except Exception:
            data = None
        TIER_CACHE[sym] = (time.monotonic(), data)
    return data or []


def reservations(keys, marks):
    pending=[]
    result = {}
    seen = set()
    for skip in range(0, 2000, 100):
        page = request("/api/v1/futures/trade/get_pending_orders",
                       {"limit": 100, "skip": skip}, credentials=keys)
        orders = page["orderList"]
        for o in orders:
            if o["orderId"] in seen:
                raise ValueError("unstable page")
            seen.add(o["orderId"])
            sym = o["symbol"]
            if str(o.get("reduceOnly")).lower() == "true" or o.get("tradeSide") == "CLOSE":
                continue
            qty = float(o["qty"]) - float(o["tradeQty"])
            if qty < 0:
                raise ValueError("invalid order")
            pending.append((o,qty))
            if sym not in marks:
                continue
            result[sym] = result.get(sym, 0) + qty * max(marks[sym], f(o.get("price")), f(o.get("triggerPrice")))
        if len(seen) >= int(page.get("total", len(seen))) and len(orders) < 100:
            return result,pending
        if not orders:
            break
    raise ValueError("incomplete orders")


def add_room(rows, keys):
    marks = {r["symbol"]: r["mark"] for r in rows}
    try:
        reserved,pending = reservations(keys, marks)
    except Exception:
        reserved,pending = None,None
    for sym in marks:
        group = [r for r in rows if r["symbol"] == sym]
        used = sum(r["notional"] for r in group)
        limits = tiers(sym)
        for r in group:
            lev = r["leverage"]
            if not limits or lev <= 0 or any(not x["validMark"] for x in group):
                continue
            cap = max((f(t.get("endValue")) for t in limits if f(t.get("leverage")) >= lev), default=0)
            r.update(cap=cap, used=used)
            if reserved is not None:
                held = reserved.get(sym, 0)
                r.update(held=held, room=max(0, cap-used-held))


    return pending

def order_stress(snap, pending):
    # Gross adverse scenario, accounting for price travel to the outermost limit.
    c = snap.get("cross")
    if not c or not snap.get("account") or pending is None:
        return None
    legs = {}
    count = 0
    added = 0.0
    for r in snap["rows"]:
        if r["marginMode"] != "CROSS":
            continue
        if not r["validMark"] or r["mark"] <= 0:
            return None
        legs.setdefault(r["symbol"], []).append((r["mark"], r["qty"], r["side"]))
    for o,qty in pending:
        if qty == 0:
            continue
        price = f(o.get("price"))
        if o.get("marginMode") != "CROSS" or price <= 0 or o.get("orderType",o.get("type","LIMIT")) != "LIMIT":
            return None
        side=str(o.get("side","")).upper()
        if side not in ("BUY","SELL","LONG","SHORT"):
            return None
        legs.setdefault(o["symbol"], []).append((price, qty, "SHORT" if side in ("SELL","SHORT") else "LONG"))
        added += price*qty
        count += 1
    if not count and c["frozen"]>0.01 and not pending:
        return None
    result=dict(count=count,added=added)
    if not legs:
        return result
    book=[]
    for sym,items in legs.items():
        levels=tiers(sym)
        if not levels:
            return result
        low=min(x[0] for x in items)
        high=max(x[0] for x in items)
        # No hedge credit. Long and short legs are stressed independently.
        for side in ("LONG","SHORT"):
            selected=[x for x in items if x[2]==side]
            if not selected:
                continue
            qty=sum(x[1] for x in selected)
            entry=sum(x[0]*x[1] for x in selected)
            book.append((sym,side,qty,entry,high if side=="SHORT" else low,levels))
    def remaining(shock):
        maintenance=loss=0
        sizes={}
        for sym,side,qty,entry,edge,levels in book:
            value=qty*edge*(1+shock if side=="SHORT" else 1-shock)
            loss += value-entry if side=="SHORT" else entry-value
            sizes[sym]=sizes.get(sym,0)+max(entry,value)
        seen=set()
        for sym,_,_,_,_,levels in book:
            if sym in seen:
                continue
            seen.add(sym)
            size=sizes[sym]
            rate=max((float(t["maintenanceMarginRate"]) for t in levels
                      if float(t["startValue"])<=size<=float(t["endValue"])),default=None)
            if rate is None or rate<=0:
                return None
            maintenance+=size*rate
        baseline=c["equity"]*(c.get("bitunix_ratio") or 0)/100
        return c["equity"]-loss-max(baseline,maintenance)
    result["after"]=remaining(0)
    result["shocks"]={str(i):remaining(i/100) for i in (10,25,50)}
    if result["after"] is None:
        return result
    if result["after"]<=0:
        result["limit"]=0
    elif remaining(1) is not None and remaining(1)>0:
        result["above100"]=True
    else:
        lo,hi=0,1
        for _ in range(18):
            mid=(lo+hi)/2
            val=remaining(mid)
            if val is None or val<=0:
                hi=mid
            else:
                lo=mid
        if remaining(hi) is not None:
            result["limit"]=lo*100
    return result


def single_room():
    snap = build_snapshot()
    if not DEMO:
        add_room(snap["rows"],dict(KEYS))
    return snap


import tempfile
import re
from pathlib import Path
from datetime import datetime, timezone

ADMIN_GATE = threading.Lock()
FAILS = []


def vault_path():
    import ledger
    return Path(ledger.state_dir()) / "portfolio-keys.json"


def connected():
    if DEMO:
        return []
    p = vault_path()
    return json.loads(p.read_bytes()) if p.is_file() else []


def sources():
    accounts = [(1, dict(KEYS))]
    for n in range(2, 101):
        api = os.getenv("BITUNIX_API_KEY_"+str(n))
        secret = os.getenv("BITUNIX_SECRET_KEY_"+str(n))
        if api or secret:
            accounts.append((n, {"api":api, "secret":secret}))
    for x in connected():
        accounts.append((x["n"],dict(api=x["api"],secret=x["secret"])))
    return accounts


def connect_account(body):
    import ledger
    global PORT_CACHE
    with ADMIN_GATE:
        now = time.monotonic()
        FAILS[:] = [t for t in FAILS if now-t<300]
        if len(FAILS)>=5:
            return dict(error="Повтори через 5 минут")
        data = ledger.load()
        if not data.get("pin") or not ledger.check_pin(data,body.get("pin")):
            FAILS.append(now)
            return dict(error="Неверный PIN бухгалтерии")
        if not ledger.writable() or DEMO:
            return dict(error="Хранилище недоступно")
        keys = {k:str(body.get(k,"")).strip() for k in ("api","secret")}
        if not all(re.fullmatch(r"[a-zA-Z0-9_./+=-]{8,512}",v) for v in keys.values()):
            return dict(error="Проверь формат ключей")
        with LOCK:
            old = connected()
            accounts = sources()
            if any(k["api"]==keys["api"] for _,k in accounts):
                return dict(error="Ключ уже подключён")
            n=next(i for i in range(2,101) if i not in dict(accounts))
            s=build_snapshot(keys)
            if not s.get("account") or s["account"].get("available") is None or not s.get("cross"):
                return dict(error="Нет доступа к балансу USDT")
            ids={r["id"] for r in s["rows"] if r["id"]}
            if ids:
                for _,k in accounts:
                    if any(r.get("positionId") in ids for r in request("/api/v1/futures/position/get_pending_positions",{"includeSubAccounts":"false"},credentials=k) or []):
                        return dict(error="Обнаружены повторные позиции")
            history=fetch_history("2025-01-01","ALL",keys)
            past={r["id"] for r in history["rows"] if r["id"]}
            if past and any(r.get("id") in past for r in history_cached()["rows"]):
                return dict(error="История уже учтена на другом счёте")
            E=s["cross"]["total_equity"]
            if body.get("mode")=="transfer":
                basis=0
            elif body.get("mode")=="manual":
                basis=float(body["basis"])
            elif body.get("mode")=="equity":
                basis=E
            else:
                return dict(error="Выбери учёт капитала")
            if not 0<=basis<1e12:
                return dict(error="Некорректная сумма")
            stamp=int(time.time()*1000)
            old.append(dict(keys,n=n,basis=basis,ts=stamp))
            path=vault_path()
            with tempfile.NamedTemporaryFile(dir=path.parent,delete=False) as t:
                t.write(json.dumps(old).encode())
                t.flush()
                os.fsync(t.fileno())
            os.replace(t.name,path)
            PORT_CACHE=(0,None)
            HIST_CACHE.clear()
            return dict(ok=True,n=n,basis=round(basis,2))


def combined():
    if DEMO:
        return build_snapshot()
    snap=portfolio()
    if not snap.get("ok") or snap.get("partial") or snap.get("totalEquity") is None:
        raise ValueError("Нет полных данных по всем счетам. Сводка приостановлена.")
    return dict(snap,cross={"total_equity":snap["totalEquity"]})


def all_history(since,side):
    rows=[]
    seen=set()
    for n,keys in sources():
        if keys["api"] in seen:
            continue
        seen.add(keys["api"])
        block=fetch_history(since,side,keys)
        for r in block["rows"]:
            rows.append(dict(r,acct=n))
    rows.sort(key=lambda r:r["ctime"] or 0)
    return dict(ok=True,since=since,count=len(rows),raw_total=len(rows),rows=rows)


def account_meters(snap):
    a=snap.get("account") or {}
    c=snap.get("cross") or {}
    if a.get("available") is None or c.get("total_equity") is None:
        return None
    locked=f(a.get("margin"),snap["totals"]["margin"])
    orders=c["frozen"]
    balance=c["available"]+locked+orders
    equity=c["total_equity"]
    loss=max(0.0,balance-equity)
    return dict(locked=locked,orders=orders,balance=balance,loss=loss,
                usage=100*(locked+orders)/equity if equity>0 else None,
                draw=100*loss/balance if balance>0 else None,
                free=max(0,c["available"]+c["upnl"]))


def portfolio():
    global PORT_CACHE
    if DEMO:
        return build_snapshot()
    if PUBLIC and PORT_CACHE[1] and time.monotonic()-PORT_CACHE[0] < 2:
        return PORT_CACHE[1]
    accounts = sources()
    seen, ids, rows, totals, notes, snapshots = set(), set(), [], {}, [], {}
    for n, keys in accounts:
        if not all(keys.values()) or keys["api"] in seen:
            notes.append(f"№{n} · проверь ключи")
            continue
        seen.add(keys["api"])
        try:
            snap = build_snapshot(keys)
            own = snap["rows"]
            current = {(r["symbol"],str(r["id"])) for r in own if r["id"]}
            if ids & current:
                notes.append(f"№{n} · пересечение счетов, пропущен")
                continue
            pending=add_room(own, keys)
            try:
                snap["stress"]=order_stress(snap,pending)
            except Exception:
                snap["stress"]=None
        except Exception:
            notes.append(f"№{n} · нет связи или прав")
            continue
        ids.update(current)
        for r in own:
            r["acct"] = n
            r["rowKey"] = sha256_hex(str(n)+":"+str(r.get("id")))[:20] if r.get("id") else None
            r.pop("id",None)
        rows.extend(own)
        notes.append(f"№{n} · {len(own)} поз.")
        snap["meters"]=account_meters(snap)
        snapshots[str(n)] = snap
        for k,v in snap["totals"].items():
            if k != "rr" and v is not None:
                totals[k] = totals.get(k,0)+v
    if not snapshots:
        return {"ok":False,"error":" · ".join(notes)}
    totals["rr"] = totals["reward"]/-totals["risk"] if totals["risk"]<0 and totals["reward"]>0 else None
    out = dict(next(iter(snapshots.values())), rows=rows, totals=totals, notes=notes,
               partial=len(snapshots)!=len(accounts), multi=len(accounts)>1)
    valid = not out["partial"] and all(v.get("account") and v.get("cross") and v["account"].get("available") is not None for v in snapshots.values())
    out["totalEquity"] = sum(v["cross"]["total_equity"] for v in snapshots.values()) if valid else None
    out["freeMargin"]=sum(v["meters"]["free"] for v in snapshots.values()) if valid else None
    if out["multi"]:
        out.pop("meters",None)
        out.pop("stress",None)
        out.update(account={"available":sum(v["cross"]["available"] for v in snapshots.values())} if valid else None,cross=None)
    if out["multi"]:
        out["accounts"] = {k:dict(v,account={"available":v["cross"]["available"]} if v.get("account") and v.get("cross") else None,notes=notes,totalEquity=v["cross"]["total_equity"] if v.get("account") and v.get("cross") else None) for k,v in snapshots.items()}
    if PUBLIC:
        PORT_CACHE = time.monotonic(),out
    return out


def build_snapshot(credentials=None):
    positions, tpsl, tickers, account = fetch_demo() if DEMO else fetch_live(credentials)

    by_pos = {}
    for o in tpsl:
        by_pos.setdefault(str(o.get("positionId")), []).append(o)

    pct = lambda a, b: ((a - b) / b * 100) if (a and b) else None
    rows = []
    tot = {"upnl": 0.0, "margin": 0.0, "notional": 0.0, "risk": 0.0, "reward": 0.0, "no_sl": 0,
           "cross_margin": 0.0, "cross_upnl": 0.0, "iso_margin": 0.0, "iso_upnl": 0.0}
    for p in positions:
        qty_raw = f(p.get("qty"))
        qty = abs(qty_raw)
        entry = f(p.get("avgOpenPrice"))
        t = tickers.get(p.get("symbol"), {})
        mark = f(t.get("markPrice")) or f(t.get("lastPrice"))
        upnl = f(p.get("unrealizedPNL"))
        side, raw_side = detect_side(p, mark, entry, upnl, qty_raw)
        sign = 1 if side == "LONG" else -1
        if not upnl and mark and entry:
            upnl = (mark - entry) * qty * sign
        margin = f(p.get("margin"))
        lev = f(p.get("leverage"))
        notional = mark * qty if mark else entry * qty
        liq = f(p.get("liqPrice"))
        liq = liq if liq > 0 else None
        cross = str(p.get("marginMode") or "").upper() == "CROSS"

        orders = by_pos.get(str(p.get("positionId")), [])
        sls = sorted({f(o.get("slPrice")) for o in orders if f(o.get("slPrice")) > 0})
        tps = sorted({f(o.get("tpPrice")) for o in orders if f(o.get("tpPrice")) > 0})
        # ближайший к цене стоп — самый «опасный», ближайший тейк — первая цель
        sl = (max(sls) if side == "LONG" else min(sls)) if sls else None
        tp = (min(tps) if side == "LONG" else max(tps)) if tps else None

        risk = (sl - entry) * qty * sign if sl else None        # PnL на стопе (обычно < 0)
        reward = (tp - entry) * qty * sign if tp else None      # PnL на тейке
        liq_loss = (liq - entry) * qty * sign if liq else None  # PnL на ликвидации
        rr = (reward / -risk) if (risk is not None and reward is not None and risk < 0) else None
        # R:R от текущей цены: сколько ещё можно заработать к тейку на каждый $ до стопа
        rr_now = None
        if sl and tp and mark:
            to_tp, to_sl = (tp - mark) * sign, (mark - sl) * sign
            rr_now = to_tp / to_sl if to_sl > 0 else None
        r_mult = (upnl / -risk) if (risk is not None and risk < 0) else None  # текущий PnL в R
        rr_liq = (reward / -liq_loss) if (reward is not None and liq_loss is not None and liq_loss < 0) else None
        # стоп сработает раньше ликвидации?
        sl_before_liq = None
        if sl and liq:
            sl_before_liq = (sl > liq) if side == "LONG" else (sl < liq)
        # запас: сколько $ убытка позиция выдержит до ликвидации при текущей цене
        liq_buffer = abs(mark - liq) * qty if (liq and mark) else None

        rows.append({
            "id": p.get("positionId"), "symbol": p.get("symbol"), "side": side, "side_raw": raw_side,
            "qty": qty, "leverage": lev, "marginMode": "CROSS" if cross else "ISOLATION",
            "entry": entry, "mark": mark, "validMark": f(t.get("markPrice")) > 0,
            "move_pct": pct(mark, entry) * sign if pct(mark, entry) is not None else None,
            "upnl": upnl, "roe": (upnl / margin * 100) if margin else None, "margin": margin,
            "notional": notional, "realized": f(p.get("realizedPNL")), "fee": f(p.get("fee")),
            "funding": f(p.get("funding")), "liq": liq,
            **funding_fields(t.get("funding"), sign, notional),
            "liq_dist": abs(pct(liq, mark)) if liq and mark else None, "liq_buffer": liq_buffer,
            "margin_rate": f(p.get("marginRate"), None),
            "sl": sl, "sl_all": sls, "sl_dist": abs(pct(sl, mark)) if sl and mark else None,
            "tp": tp, "tp_all": tps, "tp_dist": abs(pct(tp, mark)) if tp and mark else None,
            "risk": risk, "reward": reward, "rr": rr, "rr_now": rr_now, "r_mult": r_mult,
            "rr_liq": rr_liq, "liq_loss": liq_loss, "sl_before_liq": sl_before_liq,
            "ctime": p.get("ctime"),
        })
        tot["upnl"] += upnl
        tot["fund_paid"] = tot.get("fund_paid", 0.0) + f(p.get("funding"))
        if rows[-1].get("fund_rate") is not None:
            tot["fund_next"] = tot.get("fund_next", 0.0) + rows[-1]["fund_pay"]
            tot["fund_day"] = tot.get("fund_day", 0.0) + rows[-1]["fund_day"]
        tot["margin"] += margin
        tot["notional"] += notional
        tot["cross_margin" if cross else "iso_margin"] += margin
        tot["cross_upnl" if cross else "iso_upnl"] += upnl
        if risk is not None:
            tot["risk"] += risk
        else:
            tot["no_sl"] += 1
        if reward is not None:
            tot["reward"] += reward

    tot["rr"] = (tot["reward"] / -tot["risk"]) if tot["risk"] < 0 and tot["reward"] > 0 else None

    # ---- кросс: эквити, запас маржи до ликвидации счёта
    acc = account or {}
    cross_rows = [r for r in rows if r["marginMode"] == "CROSS"]
    cross = None
    if account is not None or cross_rows:
        avail, frozen = f(acc.get("available")), f(acc.get("frozen"))
        cupnl = f(acc.get("crossUnrealizedPNL")) if acc.get("crossUnrealizedPNL") is not None else tot["cross_upnl"]
        equity = avail + frozen + tot["cross_margin"] + cupnl          # кросс-эквити без изолированных позиций
        total_equity = avail + frozen + f(acc.get("margin"),tot["margin"]) + cupnl + f(acc.get("isolationUnrealizedPNL"),tot["iso_upnl"])
        # Bitunix не отдаёт поддерживающую маржу, но отдаёт цену ликвидации.
        # Для кросса liqPrice монеты — цена, при которой убыток ВСЕХ позиций по этой монете
        # съест запас счёта. Поэтому запас = |марк - ликв| * суммарный объём по монете
        # (несколько позиций одной монеты и стороны двигаются вместе). Лонг и шорт одной
        # монеты гасят друг друга — берём нетто-объём.
        groups = {}
        for r in cross_rows:
            g = groups.setdefault(r["symbol"], {"net": 0.0, "rows": []})
            g["net"] += r["qty"] * (1 if r["side"] == "LONG" else -1)
            g["rows"].append(r)
        buffers = []
        for sym, g in groups.items():
            net_side = "LONG" if g["net"] > 0 else "SHORT"
            lead = [r for r in g["rows"] if r["side"] == net_side and r["liq"] and r["mark"]]
            if lead and abs(g["net"]) > 0:
                r0 = lead[0]
                b_sym = abs(r0["mark"] - r0["liq"]) * abs(g["net"])
                for r in g["rows"]:
                    r["liq_buffer"] = b_sym      # запас общий для монеты
                buffers.append((b_sym, r0))
        buffer = min(b for b, _ in buffers) if buffers else None
        worst = min((r for _, r in buffers), key=lambda r: r["liq_dist"]) if buffers else None
        mm = max(equity - buffer, 0.0) if buffer is not None else None
        cross = {
            "equity": equity, "total_equity": total_equity, "available": avail, "frozen": frozen,
            "margin": tot["cross_margin"], "upnl": cupnl, "positions": len(cross_rows),
            "buffer": buffer,                                   # $ убытка до ликвидации счёта
            "buffer_pct": (buffer / equity * 100) if (buffer is not None and equity > 0) else None,
            "mm_est": mm,                                       # оценка поддерживающей маржи
            "risk_ratio": (mm / equity * 100) if (mm is not None and equity > 0) else None,
            "worst_symbol": worst["symbol"] if worst else None,
            "worst_liq_dist": worst["liq_dist"] if worst else None,
            "no_liq": bool(cross_rows) and buffer is None,      # Bitunix: liqPrice<=0 — риск низкий
            "bonus": f(acc.get("bonus")),
            "notional": sum(r["notional"] for r in cross_rows),
        }
        cross["leverage"] = (cross["notional"] / equity) if equity > 0 else None
        # Коэффициент маржи от самой Bitunix (одинаковый у всех кросс-позиций): ПМ / эквити
        mrs = [r["margin_rate"] for r in cross_rows if r.get("margin_rate")]
        if mrs:
            br = sorted(mrs)[len(mrs) // 2]
            # Bitunix marginRate is a fraction. Never turn 1.01 into 1.01%.
            cross["bitunix_ratio"] = br * 100
            cross["bitunix_buffer"] = equity * (1 - br)
        # Стресс: ВСЕ позиции одновременно идут против тебя на x% (типично для шортов пампов в сезон сквизов)
        mm0 = cross["mm_est"] if cross.get("mm_est") is not None else equity * (cross.get("bitunix_ratio") or 0) / 100
        # нетто по монете: лонг и шорт одной монеты не могут одновременно идти против
        adv = sum(abs(g["net"]) * (g["rows"][0]["mark"] or 0) for g in groups.values())
        cross["adverse_notional"] = adv
        if adv > 0 and equity > mm0:
            cross["all_move_pct"] = (equity - mm0) / (adv + mm0) * 100
        cross["fund_day"] = tot.get("fund_day")
        if tot.get("fund_day") and tot["fund_day"] < 0 and cross.get("buffer"):
            cross["fund_days_left"] = cross["buffer"] / -tot["fund_day"]

    # позиции одной монеты идут подряд; группы — по суммарному объёму, внутри — по стороне и времени
    gsum = {}
    for r in rows:
        gsum[r["symbol"]] = gsum.get(r["symbol"], 0.0) + abs(r["notional"])
    rows.sort(key=lambda r: (-gsum[r["symbol"]], r["symbol"], r["side"], r["ctime"] or 0))
    return {"ok": True, "demo": DEMO, "public": PUBLIC, "ts": int(time.time() * 1000), "rows": rows,
            "totals": tot, "account": account, "cross": cross}


def fetch_history(since="2026-12-11", side_filter="SHORT",credentials=None):
    """Закрытые позиции с даты (UTC). side_filter: SHORT / LONG / ALL."""
    import datetime as _dt
    start_ms = int(_dt.datetime.strptime(since, "%Y-%m-%d").replace(tzinfo=_dt.timezone.utc).timestamp() * 1000)
    items, skip = [], 0
    while True:
        data = request("/api/v1/futures/position/get_history_positions",
                       {"startTime": start_ms, "skip": skip, "limit": 100},credentials=credentials) or {}
        page = data.get("positionList", []) if isinstance(data, dict) else data
        items.extend(page)
        total = data.get("total") if isinstance(data, dict) else None
        skip += len(page)
        if skip > 5000 and (total is None or skip < int(total)):
            raise ValueError("Слишком длинная история для полного отчёта")
        if not page or len(page) < 100 or (total is not None and skip >= int(total)):
            break
    rows = []
    for p in items:
        raw = str(p.get("side", "")).upper()
        entry, close, qty, lev = f(p.get("entryPrice")), f(p.get("closePrice")), f(p.get("maxQty")), f(p.get("leverage"))
        pnl, fee, funding = f(p.get("realizedPNL")), f(p.get("fee")), f(p.get("funding"))
        side = "LONG" if raw in LONG_WORDS else "SHORT"
        gross = pnl - fee - funding
        if entry and close and abs(close - entry) / entry > 0.0005 and abs(gross) > 1e-6:
            side = "SHORT" if (close - entry) * gross < 0 else "LONG"
        if side_filter != "ALL" and side != side_filter:
            continue
        margin = entry * qty / lev if lev else 0
        move = ((entry - close) if side == "SHORT" else (close - entry)) / entry * 100 if (entry and close) else 0
        rows.append({"id": p.get("positionId"), "symbol": p.get("symbol"), "side": side, "side_raw": raw,
                     "mode": p.get("marginMode"), "lev": lev, "qty": qty, "entry": entry, "close": close,
                     "move_pct": move, "pnl": pnl, "fee": fee, "funding": funding, "margin": margin,
                     "roe_pct": pnl / margin * 100 if margin else None, "liq_qty": f(p.get("liqQty")),
                     "ctime": p.get("ctime"), "mtime": p.get("mtime")})
    rows.sort(key=lambda r: r["ctime"] or 0)
    return {"ok": True, "since": since, "count": len(rows), "raw_total": len(items), "rows": rows}


HIST_CACHE = {}


def history_cached(since="2025-01-01", side="ALL", ttl=60):
    key = (since, side, tuple(n for n,_ in sources()))
    hit = HIST_CACHE.get(key)
    if hit and time.time() - hit[0] < ttl:
        return hit[1]
    if DEMO:
        random.seed(11)
        now = int(time.time() * 1000)
        rows = [{"symbol": random.choice(["OUSDT", "EDENUSDT", "CLOUSDT", "INITUSDT"]), "side": "SHORT",
                 "pnl": random.choice([1, 1, -1]) * random.uniform(20, 700), "fee": 2.0, "funding": -1.0,
                 "mtime": now - int(i * 0.6 * 864e5), "ctime": now - int(i * 0.6 * 864e5) - 36e5} for i in range(40)]
        r = {"ok": True, "rows": rows}
    else:
        r = all_history(since, side)
    HIST_CACHE[key] = (time.time(), r)
    return r


def _ms(d):
    import datetime as _dt
    return int(_dt.datetime.strptime(d, "%Y-%m-%d").replace(tzinfo=_dt.timezone.utc).timestamp() * 1000)


def money_summary():
    """Бухгалтерия: прибыль по эквити и консервативная, распределение 50/50, доли участников, период."""
    import ledger
    data = ledger.load()
    st = data["settings"]
    snap = combined()
    cross, tot = snap.get("cross") or {}, snap["totals"]
    E = cross.get("total_equity") if cross.get("total_equity") is not None else cross.get("equity")
    if E is None:
        acc = snap.get("account") or {}
        E = f(acc.get("available")) + f(acc.get("frozen")) + f(acc.get("margin")) + tot.get("upnl", 0)
    upnl = tot.get("upnl", 0.0)
    start, start_ms = st["start_date"], _ms(st["start_date"])
    W = sum(w["amount"] for w in data["withdrawals"] if w["date"] >= start)
    D = sum(d["amount"] for d in data["deposits"] if d["date"] >= start)
    basis = sum(x["basis"] for x in connected() if x["ts"]>=start_ms)
    D += basis
    capital = st["start_balance"] + D
    p_mtm = E + W - D - st["start_balance"]              # прибыль по эквити (с плавающим PnL)
    p_cons = p_mtm - max(0.0, upnl)                       # консервативно: плавающая прибыль не считается
    dist = max(0.0, p_cons)
    r = st["reinvest_pct"] / 100
    reinvest, pool = dist * r, dist * (1 - r)
    parts = []
    for p in st["participants"]:
        acc_p = pool * p["share"] / 100
        wd = sum(w["amount"] for w in data["withdrawals"] if w["participant"] == p["id"] and w["date"] >= start)
        parts.append({**p, "accrued": acc_p, "withdrawn": wd, "available": acc_p - wd})
    # реализованная прибыль по закрытым сделкам
    now = int(time.time() * 1000)
    h = history_cached()
    rows = h.get("rows") or [] if h.get("ok") else []
    def realized(t0):
        rr = [x for x in rows if int(x.get("mtime") or 0) >= t0]
        return {"pnl": sum(x["pnl"] for x in rr), "n": len(rr), "wins": sum(1 for x in rr if x["pnl"] > 0)}
    # журнал эквити: пик прибыли и просадка
    w_before = sum(w["amount"] for w in data["withdrawals"] if w["date"] < start)
    d_before = sum(d["amount"] for d in data["deposits"] if d["date"] < start) + sum(x["basis"] for x in connected() if x["ts"]<start_ms)
    series = [(x["t"], x["e"] + (x.get("w", 0) - w_before) - (x.get("d", 0) - d_before) - st["start_balance"])
              for x in ledger.equity_log(start_ms)]
    peak = max([p_mtm] + [v for _, v in series])
    def mtm_ago(ms):
        old = [v for t, v in series if t <= now - ms]
        return (p_mtm - old[-1]) if old else None
    return {"ok": True, "ts": now, "settings": st, "equity": E, "upnl": upnl, "capital": capital,
            "withdrawn": W, "deposited": D, "account_basis":basis, "count_accounts":len(sources()), "profit_mtm": p_mtm, "profit_cons": p_cons, "roi": p_mtm / capital * 100 if capital else None,
            "distributable": dist, "reinvest": reinvest, "pool": pool, "participants": parts,
            "realized": {"day": realized(now - 864e5), "week": realized(now - 7 * 864e5), "month": realized(now - 30 * 864e5),
                         "start": realized(start_ms)},
            "mtm_week": mtm_ago(7 * 864e5), "mtm_month": mtm_ago(30 * 864e5),
            "peak": peak, "drawdown": p_mtm - peak, "drawdown_pct": (p_mtm - peak) / (st["start_balance"] + peak) * 100 if st["start_balance"] + peak else None,
            "series": series[-2000:], "history_ok": bool(h.get("ok")), "history_err": h.get("error")}


def equity_logger():
    """Раз в 10 минут пишет эквити в журнал (для просадки и динамики)."""
    import ledger
    while True:
        try:
            if (DEMO or (KEYS["api"] and KEYS["secret"])) and ledger.writable():
                with LOCK:
                    snap = combined()
                cross, tot = snap.get("cross") or {}, snap["totals"]
                e = cross.get("total_equity") if cross.get("total_equity") is not None else cross.get("equity")
                if e is not None:
                    data = ledger.load()
                    ledger.log_equity({"t": int(time.time() * 1000), "e": round(e, 4), "u": round(tot.get("upnl", 0), 4),
                                       "w": sum(w["amount"] for w in data["withdrawals"]),
                                       "d": sum(d["amount"] for d in data["deposits"])+sum(x["basis"] for x in connected())})
        except Exception as ex:
            print("equity_logger:", ex)
        time.sleep(600)


# ---------------------------------------------------------------- http
class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def authed(self):
        if PUBLIC:
            return True
        if not PASSWORD:
            # без пароля пускаем только прямые локальные запросы, не через прокси
            return not self.headers.get("X-Forwarded-For")
        for part in self.headers.get("Cookie", "").split(";"):
            k, _, v = part.strip().partition("=")
            if k == "bt_session" and v in SESSIONS:
                return True
        return False

    def same_origin(self):
        origin = self.headers.get("Origin", "")
        if not origin:
            return True
        return urllib.parse.urlparse(origin).netloc == self.headers.get("Host", "")

    def send(self, code, body, ctype="application/json", cookie=None):
        data = body if isinstance(body, bytes) else json.dumps(body).encode("utf-8")
        self.send_response(code)
        if cookie:
            self.send_header("Set-Cookie", cookie)
        if self.path=="/accounts":
            self.send_header("Content-Security-Policy","default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Type", ctype + "; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path == "/healthz":
            return self.send(200, {"ok": True})
        if not self.authed():
            if self.path.startswith("/api/"):
                return self.send(401, {"ok": False, "needLogin": True})
            return self.send(200, LOGIN.encode("utf-8"), "text/html")
        if self.path == "/accounts":
            return self.send(200,CONNECT_PAGE.encode("utf-8"),"text/html")
        if self.path == "/link-8eed01c7.txt":
            return self.send(200,b'python3 - <<\'PUMP_END\'\nfrom pathlib import Path\nimport zlib,base64,hashlib,json,os,tempfile,shutil,subprocess\np=Path(\'/opt/pump-terminal/app/static/app.html\')\nif not p.is_file() or p.is_symlink():raise SystemExit(\'STOP: check template path\')\nold=p.read_bytes()\nsha=lambda data:hashlib.sha256(data).hexdigest()\ntarget=\'8eed01c75ed1f65740406a523ef54548e8f8fc7eb49e1c6480d34b3b9c744c40\'\nif sha(old)==target:raise SystemExit(\'Already installed\')\nif sha(old)!=\'289562d3c93921cfba962d3cd739e62e5b94f06af749ecde491f2602aacdbc29\':raise SystemExit(\'STOP: different version, no changes\')\nblob=\'\'\'ePltI3p4i442NLYEdjuApImOghJ0/DQzLzs1JbgyNyk/BxpBoUE+wamJRckZAYlFibnFGpB1uCEZmcDknA87lhbkRnvwztgSDXV7dc1ow1hw8AIDELTFTL0YbCLocsuS/NCCAlBdWgzqrsTkwRaz5ecGQE+TBdqrHxftqBtloGsZW22oY2xUCwo/FX29ktTiEg1kJ4JORQYZghldKAbao/oLGFfgiLMHxxyoPUkw6kCWKMXq\nKIDCzAwcZsDOhRIomlAsAppFhWgDWRULAFtHg4E=\'\'\'\ndata=base64.b64decode(blob.replace(\'\\n\',\'\'),validate=True)\nd=zlib.decompressobj(zdict=old)\nchanges=json.loads(d.decompress(data)+d.flush())\nlines=old.decode().splitlines(True)\nfor i,j,text in reversed(changes):lines[i:j]=[text]\nnew=\'\'.join(lines).encode()\nif sha(new)!=target:raise SystemExit(\'STOP: checksum mismatch\')\nbackup=Path(tempfile.mkdtemp(prefix=\'pump-chart-\',dir=\'/root\'))/\'app.html\'\nshutil.copy2(p,backup)\nif backup.read_bytes()!=old:raise SystemExit(\'STOP: backup mismatch\')\nprint(\'Backup:\',backup,flush=True)\nstat=p.stat()\ndef install(data):\n    with tempfile.TemporaryDirectory(dir=p.parent) as tmp:\n        f=Path(tmp)/\'app.html\'\n        f.write_bytes(data)\n        os.chown(f,stat.st_uid,stat.st_gid)\n        shutil.copymode(p,f)\n        os.replace(f,p)\nif p.read_bytes()!=old:raise SystemExit(\'STOP: changed on disk\')\ntry:\n    install(new)\n    page=subprocess.check_output([\'curl\',\'-fsS\',\'--max-time\',\'20\',\'https://terminal.lookup.markets/app?chart=\'+target[:12]])\n    if not all(x in page for x in (b\'const linkedSymbol\',b\'const fromPosition\',b\'id="jumps"\')):raise RuntimeError(\'Live check failed\')\nexcept BaseException:\n    if p.read_bytes()==new:install(old)\n    print(\'Check failed. Rollback attempted.\')\n    raise\nprint(\'LINK OK\')\nPUMP_END',"text/plain")
        if self.path == "/spring-289562d3.txt":
            import zlib,base64
            return self.send(200,zlib.decompress(base64.b64decode(SPRING_INSTALLER)),"text/plain")
        if self.path in ("/", "/index.html"):
            return self.send(200, PAGE.encode("utf-8"), "text/html")
        if self.path.rstrip("/") == "/money":
            try:
                with open(os.path.join(HERE, "money.html"), encoding="utf-8") as fh:
                    return self.send(200, fh.read().encode("utf-8"), "text/html")
            except OSError:
                return self.send(404, {"error": "money.html не найден"})
        if self.path == "/api/money":
            import ledger
            try:
                with LOCK:
                    summ = money_summary()
            except Exception as e:
                summ = {"ok": False, "error": str(e)}
            return self.send(200, {"ok": True, "ledger": ledger.public(ledger.load()), "summary": summ})
        if self.path.startswith("/api/bb/"):
            code, body = binance_proxy(self.path[len("/api/bb"):], "https://api.bybit.com", ("/v5/market/",))
            return self.send(code, body)
        if self.path.startswith("/api/bn/"):
            code, body = binance_proxy(self.path[len("/api/bn"):])
            return self.send(code, body)
        if self.path == "/api/pumps":
            return self.send(200, pumps_api())
        if self.path == "/api/bt":
            return self.send(200, bt_report())
        if self.path == "/api/charged":
            return self.send(200, charged_api())
        if self.path == "/api/sqzreport":
            return self.send(200, text_file("sqz_report.txt"))
        if self.path == "/api/shortreport":
            return self.send(200, text_file("short_report.txt"))
        if self.path == "/api/dumpreport":
            return self.send(200, text_file("dump_report.txt"))
        if self.path == "/api/status":
            return self.send(200, {"hasKeys": bool(KEYS["api"] and KEYS["secret"]) or DEMO, "demo": DEMO})
        if self.path.startswith("/api/bybit/"):
            return self.bybit_get()
        if self.path.rstrip("/") in ("/bybit",):
            return self.send(200, BYBIT_PAGE.encode("utf-8"), "text/html")
        if self.path.startswith("/api/history"):
            if not DEMO and not (KEYS["api"] and KEYS["secret"]):
                return self.send(200, {"ok": False, "needKeys": True})
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            since = (q.get("since") or ["2026-12-11"])[0]
            side = (q.get("side") or ["SHORT"])[0].upper()
            try:
                time.strptime(since, "%Y-%m-%d")
                if side not in ("SHORT", "LONG", "ALL"):
                    raise ValueError("side")
                return self.send(200, history_cached(since, side) if since == "2025-01-01" else all_history(since, side))
            except Exception as e:
                return self.send(200, {"ok": False, "error": str(e)})
        if self.path == "/api/snapshot":
            if not DEMO and not (KEYS["api"] and KEYS["secret"]) and not (PUBLIC and os.getenv("BITUNIX_API_KEY_2")):
                return self.send(200, {"ok": False, "needKeys": True, "public": PUBLIC})
            try:
                with LOCK:
                    return self.send(200, portfolio() if PUBLIC or PASSWORD else single_room())
            except Exception as e:
                return self.send(200, {"ok": False, "error": str(e)})
        self.send(404, {"error": "not found"})

    def bybit_get(self):
        import bybit
        u = urllib.parse.urlparse(self.path)
        q = {k: v[0] for k, v in urllib.parse.parse_qs(u.query).items()}
        route = u.path[len("/api/bybit/"):]

        def ms(v, default):
            if not v:
                return default
            if str(v).isdigit():
                return int(v)
            import datetime as _dt
            fmt = "%Y-%m-%dT%H:%M" if "T" in v else "%Y-%m-%d"
            return int(_dt.datetime.strptime(v, fmt).replace(tzinfo=_dt.timezone.utc).timestamp() * 1000)
        try:
            if route == "status":
                return self.send(200, {"ok": True, "hasKeys": bybit.has_keys(), "paired": bool(bybit._state["token"])})
            if route == "ping":
                return self.send(200, {"ok": True, "ping": bybit.ping()})
            if route == "pair":
                if not bybit.has_keys():
                    return self.send(200, {"ok": False, "error": "нет BYBIT_API_KEY/BYBIT_SECRET_KEY на сервере"})
                tok = bybit.pair()
                if not tok:
                    return self.send(403, {"ok": False, "error": "код уже выдан; перезапусти сервис, чтобы выдать новый"})
                return self.send(200, {"ok": True, "token": tok})
            if not bybit.check(q.get("token")):
                return self.send(403, {"ok": False, "error": "нужен код доступа"})
            now = int(time.time() * 1000)
            start, end = ms(q.get("from"), now - 30 * 86_400_000), ms(q.get("to"), now)
            if route == "account":
                return self.send(200, {"ok": True, **bybit.account_info()})
            if route == "history":
                return self.send(200, bybit.history(q.get("kind", "txlog"), start, end, q.get("symbol")))
            if route == "market":
                return self.send(200, bybit.market(q.get("kind", "mark"), q.get("symbol", "").upper(), start, end,
                                                   q.get("interval", "1")))
            return self.send(404, {"ok": False, "error": "unknown"})
        except Exception as e:
            return self.send(200, {"ok": False, "error": str(e)})

    def do_POST(self):
        # принимаем только запросы со своей же страницы
        if not self.same_origin():
            return self.send(403, {"error": "forbidden"})
        n = min(int(self.headers.get("Content-Length", "0") or 0), 10000)
        try:
            body = json.loads(self.rfile.read(n) or b"{}")
        except json.JSONDecodeError:
            body = {}
        if self.path == "/api/connect-account":
            if not self.authed() or not self.headers.get("Origin","").startswith("https://") or self.headers.get_content_type()!="application/json" or not isinstance(body,dict):
                return self.send(403,{"error":"Отказано"})
            try:
                result=connect_account(body)
            except Exception:
                result=dict(error="Не удалось проверить счёт. Проверь чтение баланса, позиций, истории и привязку IP.")
            return self.send(200,result)
        if self.path.startswith("/api/money/"):
            import ledger
            ok, res = ledger.apply(self.path[len("/api/money/"):], body)
            return self.send(200, {"ok": True, "ledger": res} if ok else {"ok": False, "error": res})
        if self.path == "/api/bybit/keys":
            import bybit
            if bybit.has_keys():
                return self.send(403, {"ok": False, "error": "Ключи Bybit уже заданы. Чтобы заменить — перезапусти сервис."})
            k, sec = str(body.get("api", "")).strip(), str(body.get("secret", "")).strip()
            if not (8 <= len(k) <= 128 and 8 <= len(sec) <= 256) or not (k.isalnum() and sec.isalnum()):
                return self.send(200, {"ok": False, "error": "Похоже, ключ или секрет вставлены неполностью"})
            os.environ["BYBIT_API_KEY"], os.environ["BYBIT_SECRET_KEY"] = k, sec
            try:
                info = bybit.call("/v5/user/query-api", tries=1, timeout=8)
                return self.send(200, {"ok": True, "readOnly": info.get("readOnly"), "ips": info.get("ips")})
            except Exception as e:
                os.environ.pop("BYBIT_API_KEY", None); os.environ.pop("BYBIT_SECRET_KEY", None)
                return self.send(200, {"ok": False, "error": "Bybit не принял ключ: " + str(e)[:200]})
        if self.path == "/api/login":
            time.sleep(0.5)  # притормаживаем перебор пароля
            if PASSWORD and hmac.compare_digest(str(body.get("password", "")), PASSWORD):
                tok = secrets.token_urlsafe(32)
                SESSIONS.add(tok)
                secure = "; Secure" if self.headers.get("X-Forwarded-Proto") == "https" else ""
                return self.send(200, {"ok": True},
                                 cookie=f"bt_session={tok}; HttpOnly; SameSite=Strict; Path=/; Max-Age=2592000{secure}")
            return self.send(200, {"ok": False})
        if not self.authed():
            return self.send(401, {"ok": False, "needLogin": True})
        if PUBLIC and self.path in ("/api/keys", "/api/logout"):
            return self.send(403, {"ok": False, "error": "public mode: keys are set on the server"})
        if self.path == "/api/keys":
            KEYS["api"] = (body.get("api") or "").strip()
            KEYS["secret"] = (body.get("secret") or "").strip()
            return self.send(200, {"ok": True})
        if self.path == "/api/logout":
            KEYS["api"] = KEYS["secret"] = ""
            return self.send(200, {"ok": True})
        self.send(404, {"error": "not found"})


SPRING_INSTALLER = b'eJyVWdlyq0qWffdXuOrFduBr5ulEOTqQGCUQsxBUV9xgnmcQEl/fyD7n1r3RXQ/Ng8hhZ+baK3cOLHX3KWsb9Pm353/840WzFe137sS+PCVDWz93/pRVefCc1107TM/aln36mV638vfAH2MCe8/88WH2Xoxt896O71Ncd0lexe9jNk959T7OQTe0YTyOT93no5PXF7DtJrCb6+63KR7qvPEr0O86cJz8KQ8fyY9sqquXt6c8eW7a6bn7yMffH32+vj23w3d2vNdV3pSvbz8GPx/jZ/M+biNzt3x6fTEtVfvxHGZxWD4/4FT+FH+5s3XZVtFn9zHEfvR7cJ/i8fXtacz8z8qvg8h/jvzJ//HTo4+tHMGJ10fZ20cW36I8jcdpazD5QxpPny8IReMEEqEhjdIIHCaBT39lIxKlYwKJ8YDGEojwExKj4zCKMRpOEAJCfD+MghChXx4ObqO8bqDePj+/u/0//GGqB977c95sFFVVHH1T86vl3z5fSJ9MfBQOAwRBoRCLAwgOowRHEwgNfTTE6AQPsIhG0Q0y7YdxBNFUSJJhsmEjUJh6+Y8sRnmSxEPcTM/XeBjzbY63Kdm49ZuNjA1HULXB58vLS6zV8+5MtOQZDgL6KvEJNgy7E9tx52PHWceyXgg0cKXLkY2YbtwfnVZmnYuVN/eM53qnCtN9OFdVakIIGZMs00AtMJkoU5aI3N225mykwSyYJYTZzKDCsjXRcXu5LWl83Jcqjsp1NBJebWkNQtddeeiPV/xiXnqa1Nj6AKV4eDlfCJfSIoI/oVwVjXGDg9eTOHfJdENqQ4Zp/BbRAHau6CvAiwEN2E0G+xQanXYQMRnB/maIAh8iiXF80gNmZ662iIZ33LKv7Ihg99LyM8sKzKUARLXN9tkgrPA6AppdCqtlzTda1HeH4xLSTITkBoPsldPd4P3GB/3KDQIRnpEIZ/OR1focOFSa0bdZng0+SZH1YBZXX1FNvKinS19hQUSvONI0fR+f8fV+Sk3aoyFonXMeiDshU5X9jozEHQTfWFne7YjiZHumX7QKV+aHi+fsoQNakmeOaRFA2Lvxyq++gValRwsXZSHKFTN3CLqDQ7SXCfUpFm3UkzUickw5KJTyOu02/p3ak+Z8DWku2HWOMieqd0yVcwfHSGmTto0LmV+E+UGeTdOgqYN01Ds1OzOjYGTLyW0jt1DuWaZyDgmBd4S1PMQSpgoKmzTlG9iG3MhE4uQattcRFLP0xOIFhEtSbXG0EkKCeUogb2CQub/hHm4tBzSym3I3hkCexGRpVyOR79Qdhi9R0FwbzXRVje8tx4LJJDpLqTjDjY46TuPdSoI2B3UPEqjutnv0SU3vPaYgGBgC4oUmjgBtxNW5F9ALgRp3OFEanIALlajnSbxI9EoxiH7QOBcNT9id5++nfTEdhjqZWSK8oPR+cQJRG05XZEXIwE+Qu+LTRj3fayRTb7cd1yhscOe0gLKYowWOaNTd+ruPOltQmDhs0wghimqF+akeWcx1RbUjnVV0cIFvV0yU890lkVgNSeEyCOrTjR132ZrQuIBwk25Meyw+6cPaS2uvdkdSHi8LaPd0Z/BrpZkCAwmnpwsqdVqb5kp3O/Yx71Dn/Er5J8eP2QxeFEpVCjh3Wl+HidPY0xdt3w9ODTCqDJbnNR0gXqiqextXVgte930TpDq8TmSx9O1p7UfVnKe4Co79+eTB+phkRVZj1hj5Oq4615BBLFMmB7EJwlRCWQDdDd7VW0etj/IO2GmuhIISCdKB4iP9mYG5tGgaAcrEEdWI0osrYG3kXmytYhUuw8KRozw2mm5w9DVSprhH4IsMzPh47fsWZkWMLJ+mfJkmStVnyCaP0LAf9DjI/Yuk0ivE7wXxJA+hQBYqlhwugr9OoFjMddO0MXdZ01DzyGkn3+99QG37Vwa3rTu0C1zQeYGABHTwY9S1rrYPOuMQrjZoz7DH9UFUopPJ9oJrVKRxzfQZ1fMk669zKGfY0OA0dctC+gDsad0i+eEan31arIIonZPGQyNDNwhlBDkSbCJcFASI7Z2a2ObTJomjWGkX6nBdSwGbfBgmDjlJUUwJxZdeNC/hk48QA2ujochEXtVADtG5kagg9wCLibMvSTArD1lQXVSgSqEt3gwJGeUoultnp9O0aLciZRlO22Jeq3UJiNEmIlod3PFGnmoPR/tUWi3PxqBMp0Bs25VonlbE2N6TpJXAfNrblol0umpmF8beGZ3QCj4RHVfgeogkEodFd9yburwdCAV9nFcUqegUwpq5gQJut+PibFRFSJFwKWH6hO5V11BEHVBKjfU5VaDUWAnuwa0QEoVTyJNTTE860nYM3DsnhYwt3fciHFWWTExCKIRrZljOphbGxXE36yploamDzLeDfddtyxtOeeGCI+GOsmTLnJmO8UUqt2OiGa7lbUpyVyQO5pqkChyfTiTGYqWpTypgywjh0KdIGcTO7uTG1gaj2bers14gHN8J95bg9fRaI8LpgN7cZRTii1aF+cqLDCGLV0XAbJO5zaJRNVOxKhhRIxqyCuXUVcmsFTqQUTLG7nM500gm6PZeyVlMgKaUKeXa08z7hkNdMiOvLmdP6sRJpXQspt2LpZzoFp9Dxjj1qMPUo3skSWa6A8ZxpnL/HLa6Xzv6viIWp9s1t32vyWlmSWGNgtBholvyMs4H4kBVCIXAPSC1t+h2IEVOjrqA8NWB7e5nFOH7PQYV8rWLxZop4ZivBpmzJ4xil6acsZmQOoxPM+NYs+56GwU8hQ7n4yIGk3468UnmzGU/GQOB28IgsCgqtCSl1htTkX4oNGGs84tbi2dvdHS+QfWnuU25LtxdzEA8wYu6cDark2PvXI9+HPoIkGwnQcHlaA1W+4HDAS5MKiQLziJj7yHIh4BKJ4NqEGzGEogAm8FgyMAW8RSk9gnwago373CzOUnee2rDIMfUulg3RrJ9MeT3y7GXTltDgxzLknLyy+CSTsxot+ouHO68LxW3al3PgQ4dWW13D9krmnGQJuieivkqXS/8Co+0LQPRDkDcXZr2vn5KVdxu6Oa4gupePx+8ElWdi9PB/crhMPLkdv2xA2FvasLwgPD60fQGca45bLhhnEjY3STSXOeGeGmNi2UOS6QjCcXXjHWFsZnzd148aIMwtGN1hLQSFysnqY4iC4ftaaBlbg0Rh+TvpHusgFParS1IqusxveSUWNN6HYLyoYsIxGeBYR+JEZ+ihiDK/gXcAgH2dii8y02TRxQIAADMluZWBraq0K/Ky4WJoKN6JqBWrGpA2pldndhYgMwkeBF4tfWHiveiBU1Q77LAxlF7kPxUU5MEHePOjW/WIoHDxAb+MOn62bsd3Eo/ztJwdTFewaztrib6Ig2ULJVIYzMoiW44WdJL2tlVgEoOEfVWdfA9OZynbEl9la2MmQVE+XCNNTIRTipdGHnegVYCqXuZP7i3GJghseeYmuv1O+3uY88o2YSoLXKBhfhOD0OHNvxISgg+i71xS/Ejsmgdf9a3s5X2q0Gt7CWo2Ha/M27IbuxgBY90bk87zIyESwvQ48rVVpQDK3GMMnWfR0/0DO/2Tq9mbmAepubQ7pScymSmSe/R+ZqfdlKRZsFyX1asSA0xMU5+ThrljfQ4bpVRCVL6uclb3Rpc27aVy9EWtQQ3HWMVQ+GKxEzEccf9MRl4SCJtQ+wqVMKAvlsr1IwZMFDBMYMOjr0ssznXwlxw4Rj6aq46nhwr2f3O4zCVQVG57k0+LSC3sGEgmRS0UwlAiYel0i+zGCK7mzy6LjZ5cBHsgRUHWp04eoAv+FfBW2hFKMJjM5zum8NBr8BTjugdanO7IsZv7N1vbgx2qA9FiCyNv3NNDDsslJvVhIeXYjtkN1AMVXWkOUZleaIVnIWQUwDwUrMwjb1ALcCk7mP2gMG1ltz3AuS5QXOG+kNXzG7ITtHjZuknh9ykdj6OjoSBQbaFK2za5qfUDRTZ0djKFWJsvuMF7y/BwdwLMhWeQEpT1qC+qLWZLHuBzoTErYhjQdWNWF6DUzudKTbT1bGwyTo4zNudri397dZ91Q2DQManQZQRc9Xm2u2yqvMEJboFKyZEzJxcK4I50CCO4QOY7kI28HwTqAeYYi8ZroSgslwF2lnOgz/Sea7gArDj+aMMg6GKpxjkY/mK7C2dWhfNd6B08lTBm1rMSLyctl1Z2aIlugSQLGJ7O9QGxSzrqUNK9lK63Mobc7FW0Vqy/AmndvZlVRmsnHmho7MC1E5hBdE8st+Td+Oa6NsnUrMcOKLpOiACAPx8wq5aMKw7hGl6J+VFvAduPZ7K9pOkK6MGWLfDVRiLgAJpqt2zeC7Fh2tmtr3cmIDnJvfzaMaJdy4E7ajgCOu7KgqyWYpomXBAjx57QVFZGpe7tw3GbUfE0lm1HWLbHeJkHCv72NcuyPNniVfCVVoFmvPv+bwOrLjPVFOKKv4OeNt3SFvKVYObh6K7AFGl3P0rm6d9HcdkbK5wT8XttStsxxqt0gXmppKAhJCosFT1/Y2Z1Rs3Rcdqu9ECDHSFucU5FEwAj2yO5Bqr0gnEgU+bRwOkYPwqF3deczsdPoDHuYezI79wUO21uimcWHv73hVqVwQGzHBPeIkvlysU+OFspkRnaei28/aBwUqLBQa1SlE9nIzSDnHSPS03jGrE2Ar2IdZN7kqYbkJwo3cj63C0EUEbMPG8hJcrihCZAMqYyjdhlE2NwlF06A7KiHXGII8nwFAdexAdlC7b0WuvpFY2Ujz5AO9BDj9pUIhhcLEuR07BJltIFiNJmNjlo1sRG4MxAY6VqOFTEjK3Sy5VYIaiS29z7hw4XqYUd52IcTu/w2oxGvHp2jE3usWwOuBOWNbpDGmEsr+i2Oww2x3Wz7ymIYWiWI9SImGIop4uzorQSnqGGHIFEwCGpHSf7obtLlhNZzpJobSSzMiWYK+hANXJatROohA5N6l3cO+JDuKguWbhibHFAwUrQ2uxwX7ykrPgQf6g9WzUK4ViUree6kh3LxIGiQMhOEo9FVqt1W0uHAebuWaH/tiDYBMjqMRYzhPEqr50NANFpBzOzniXjtkLRQhUtTknYGB94EFlr4EuFwDgGhY77NSC+ogJ12p9eXl5euhKn98i2kdAYFEctlH8+tBTPoa4q/wwfn357+bl/eXl7f3qV/lmH39awxy/PUWfDwXu49Gk7oZ4HNugeF2jPJw+H4LQ00955vOhyX1UrR+Nr9GfrL8lLSD6SKp5zF7f3p6qvNnMt7YfP2G8fYxdlU9f5a/fgybt8Jy/F+9TfJue8+Z5iB+KUBy9/hzt7ceX9T/zH8W/Pv/5sPrXUxMvny8vH0WbN69ftW8fcfM9wC8FazN5+9t/1r7+pOWNc/1c52PtT+FDyduWSTn/lBR/iY4fdRk90q+bn0l++3z5Uhk3gMP028t7lA+fL+DQttPL2xv48ofQ+PQtVX6EbXdHXrv3756/EH4n/6IX/u3B039E+t3gzzi7IW+26t1XxY+Xn72/f3H/cz4fyudn9/F4bcREcfJL6vueqR9Pz9uz5FP2/IejVvyQYv3hzuZDHE7tcH99uNd9dP5DrXt79sfnqe6+mz6e5CdTdfcX1/+o/liGfIp/Ovk17B917fgRZu3SvCbvD4gbzt/nPPojnebRv23/RGX9mOfN0b909Cu0k/dvgv8/3H4HWvTcNs9RPpYbt9Nw//bwF1+PaPoq6Pw0/vy39vzxFUG/t/PUzdPrP1/Ceai2pfVbMpqP12+1f/ttyut4yyDQ9pNNUzf+AMFfAvW2itpHINT+UMbT+BCp/+srrD5fgO/Y/ecPGPnXv74H/6lbPwDdHkvlAeb5sX6+cq/BSzI34ZRvfoyP6Eg1v4k3OP+r3PCb8lGcR59/L7ZIHv++Be5Peoy5eQDmhqEdXl/k/Br/VLwTP/+WiONbGHfT827bYriv5Nbxj1/4/sr75+dG3I9fJH7tIV8kfofu/k/9fjwbbVU9YvjZnx7ROG1lL9/mX8B+xbupGdJJeFaPW+Wvfxb+B8nwHaw='
CONNECT_PAGE = '<!doctype html><html lang="ru"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Bitunix · Подключить счёт</title>\n<style>*{box-sizing:border-box}body{background:#0d121b;color:#eff4fc;font:15px/1.5 system-ui;margin:0}main{max-width:510px;margin:4vh auto;padding:24px}a{color:#74dfc9}form{background:#161f2f;border:1px solid #29384f;border-radius:20px;padding:22px}input,select,button{font:inherit;width:100%;padding:12px;border:1px solid #334964;border-radius:10px;background:#0e1726;color:inherit;margin:5px 0 15px}button{color:#0a2521;background:#6be1c4;font-weight:650;cursor:pointer}small{color:#a7bacd;display:block;margin-bottom:12px}output{color:#ffdc95}h1{font-size:26px}input[type=checkbox]{width:auto}</style>\n<main><a href="./">← Все позиции</a><h1>Подключить счёт Bitunix</h1>\n<p>Позиции и финансовая сводка будут видны всем. Используй отдельный ключ только для чтения. Ключи сохраняются на сервере.</p>\n<form id="connect" autocomplete="off" method="post">\n<label>API Key<input required type="password" id="api" maxlength="512" autocomplete="off"></label>\n<label>Secret Key<input required type="password" id="secret" maxlength="512" autocomplete="new-password"></label>\n<label>Как учитывать капитал<select id="mode"><option value="equity">Текущий капитал — взнос</option><option value="transfer" selected>Перевод внутри портфеля</option><option value="manual">Указать сумму взноса</option></select></label>\n<input id="basis" hidden type="number" step="any" min="0" placeholder="Взнос в USDT">\n<small id="hint">Деньги уже учтены на основном счёте. Внешний взнос равен нулю. Капитал и сделки субаккаунта появятся в общей сводке.</small>\n<label>PIN из «Денег»<input required type="password" id="pin" maxlength="32" autocomplete="off"></label>\n<label><input required type="checkbox"> Это отдельный счёт, его позиции ещё не учтены</label>\n<button>Проверить и объединить</button><output role="status"></output></form>\n<p><a href="money">Открыть бухгалтерию →</a></p></main>\n<script>\nconst $=s=>document.querySelector(s), form=$(\'form\'), out=$(\'output\');\n$(\'#mode\').onchange=()=>{\n const m=$(\'#mode\').value;\n $(\'#basis\').hidden=m!==\'manual\';$(\'#basis\').required=m===\'manual\';\n $(\'#hint\').textContent=m===\'transfer\'?\'Только если капитал уже учтён в общей базе и перевод не записан как вывод. Внешний взнос равен нулю.\':m===\'manual\'?\'Введи внешнюю часть капитала, которую ещё не записывал в пополнения.\':\'Текущий капитал будет учтён как взнос. Прошлые сделки останутся в истории.\';\n};\nform.onsubmit=async e=>{\n e.preventDefault();$(\'button\').disabled=true;out.textContent=\'Проверяю доступ и пересечения позиций…\';\n const body=JSON.stringify(Object.fromEntries([\'api\',\'secret\',\'pin\',\'mode\',\'basis\'].map(k=>[k,$(\'#\'+k).value])));\n for(const k of [\'api\',\'secret\',\'pin\'])$(\'#\'+k).value=\'\';\n try{const a=await (await fetch(\'api/connect-account\',{method:\'POST\',headers:{\'Content-Type\':\'application/json\'},body})).json();\n if(a.ok){out.textContent=\'Счёт №\'+a.n+\' подключён. Учтённый взнос \'+a.basis+\' USDT.\';location.replace(\'./\');return}\n out.textContent=a.error||\'Проверка не прошла\';\n }catch{out.textContent=\'Нет ответа. Проверь список счетов перед повтором.\'}\n $(\'button\').disabled=false\n}\n</script></html>\n'
PAGE = r"""<!DOCTYPE html>
<html lang="ru"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Bitunix Terminal</title>
<style>
:root{--bg:#0b0e13;--panel:#121722;--line:#1f2633;--txt:#d7dde8;--mut:#7c8799;--g:#26c281;--r:#ef5350;--y:#f5b041;--b:#4c9aff}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--txt);font:13px/1.45 ui-monospace,SFMono-Regular,Menlo,Consolas,monospace}
header{display:flex;flex-wrap:wrap;align-items:center;gap:10px;padding:12px 20px;border-bottom:1px solid var(--line);position:sticky;top:0;background:var(--bg);z-index:2}
header h1{font-size:14px;margin:0;letter-spacing:.08em}header .sp{flex:1}
.tabs{display:flex;gap:4px}.tabs a{padding:5px 12px;border:1px solid var(--line);border-radius:6px;color:var(--mut);text-decoration:none}
.tabs a[aria-current]{background:var(--panel);color:var(--txt);border-color:var(--b)}
.dot{width:8px;height:8px;border-radius:50%;background:var(--mut);display:inline-block;margin-right:6px}.dot.on{background:var(--g);box-shadow:0 0 8px var(--g)}.dot.err{background:var(--r)}
button,select,input{font:inherit;color:var(--txt);background:var(--panel);border:1px solid var(--line);border-radius:6px;padding:6px 10px}
button{cursor:pointer}button:hover{border-color:var(--b)}
main{padding:16px 20px}
.cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:10px;margin-bottom:16px}
.card{background:var(--panel);border:1px solid var(--line);border-radius:8px;padding:10px 12px}
.card .k{color:var(--mut);font-size:11px;text-transform:uppercase;letter-spacing:.06em}.card .v{font-size:18px;margin-top:4px}
.wrap{overflow-x:auto;border:1px solid var(--line);border-radius:8px}
table{width:100%;border-collapse:collapse;white-space:nowrap}
th,td{padding:8px 10px;text-align:right;border-bottom:1px solid var(--line)}
th{color:var(--mut);font-weight:normal;font-size:11px;text-transform:uppercase;background:var(--panel);position:sticky;top:0}
td:first-child,th:first-child{text-align:left}tr:hover td{background:#151b27}
tr.gh td{background:color-mix(in srgb,var(--gc) 16%,var(--bg));border-top:2px solid var(--gc)}
tr.gh td:first-child{box-shadow:inset 5px 0 0 var(--gc)}tr.gh td:first-child b{color:var(--gc)}
tr.gc td{background:color-mix(in srgb,var(--gc) 6%,var(--bg))}tr.gc td:first-child{box-shadow:inset 5px 0 0 var(--gc);padding-left:28px}
tr.gc:hover td,tr.gh:hover td{background:color-mix(in srgb,var(--gc) 22%,var(--bg))}
tr.gc.last td{border-bottom:2px solid var(--gc)}tr.solo td{border-top:2px solid var(--line)}
tr.gc+tr.gh td{border-top-width:2px}tr.spacer td{padding:3px;border:0;background:var(--bg)}
.cnt{display:inline-block;background:var(--gc);color:#0b0e13;font-weight:600;border-radius:9px;padding:0 7px;font-size:11px;margin-left:6px}
.g{color:var(--g)}.r{color:var(--r)}.y{color:var(--y)}.m{color:var(--mut)}
.tag{display:inline-block;padding:1px 6px;border-radius:4px;font-size:11px}
.tag.L{background:rgba(38,194,129,.15);color:var(--g)}.tag.S{background:rgba(239,83,80,.15);color:var(--r)}
.sub{display:block;color:var(--mut);font-size:11px}
.bar{height:4px;background:var(--line);border-radius:2px;margin-top:4px;position:relative;min-width:120px}
.bar i{position:absolute;top:-3px;width:2px;height:10px;border-radius:1px}
.empty{padding:40px;text-align:center;color:var(--mut)}
.cbtn{font:inherit;font-size:11px;padding:2px 7px;margin-left:6px;border-radius:5px;background:transparent;border:1px solid #2c3a52;color:#9fb3d1;cursor:pointer;vertical-align:1px}
#extras{margin:0 0 12px;color:var(--mut)}#extras summary{cursor:pointer;padding:5px 0}
#positionDetails{background:var(--panel);color:var(--txt);border:1px solid var(--line);border-radius:16px;width:min(420px,90vw);max-height:85vh;padding:20px;box-sizing:border-box}
#positionDetails::backdrop{background:#02060bbf}#positionDetails form{float:right}#positionDetails h3{margin:3px 0 18px}
.detailRoom{padding:12px;background:var(--bg);border-radius:10px;line-height:1.55;margin-bottom:8px}.detailRoom b{display:block;font-size:17px}
#positionDetails small,dt{color:var(--mut)}#positionDetails dl>div{display:flex;justify-content:space-between;border-bottom:1px solid var(--line);padding:8px 0}dd{text-align:right;margin:0;max-width:65%;overflow-wrap:anywhere}
#tb tr[data-row]{cursor:pointer}@media(max-width:920px){header{position:static;padding:10px 12px}.tabs{flex-wrap:wrap}.tabs a{padding:5px 8px}main{padding:10px}.wrap table{white-space:normal}.wrap thead{display:none}.wrap tr:not(.spacer){display:grid;grid-template-columns:repeat(3,minmax(0,1fr))}.wrap tr.spacer{display:none}.wrap td{min-width:0;overflow-wrap:anywhere;text-align:left;font-size:12px}.wrap td:first-child,.wrap td:last-child{grid-column:1/-1}.wrap td:nth-child(6){grid-column:span 2}.wrap td:nth-child(n+2):nth-child(-n+6):before{display:block;color:var(--mut);font-size:10px}.wrap td:nth-child(2):before{content:"Объём, USDT"}.wrap td:nth-child(3):before{content:"Вход"}.wrap td:nth-child(4):before{content:"PnL, USDT"}.wrap td:nth-child(5):before{content:"Фандинг / 24ч"}.wrap td:nth-child(6):before{content:"До ликв."}}#tb td{padding-top:6px;padding-bottom:6px}.pumpJump{display:inline-block;text-decoration:none;background:#15394a;color:#83dfef;border-radius:6px;padding:5px 8px;font-size:12px;margin-left:6px}.pumpJump:hover{background:#20546b}
#tb .cbtn{font-size:12px;padding:4px 7px}.cbtn:hover{border-color:var(--b);color:#fff}
#chm{position:fixed;inset:0;z-index:20;background:rgba(5,7,10,.72);display:none;align-items:center;justify-content:center;padding:2vh 2vw}
#chm.on{display:flex}
#chBox{background:var(--panel);border:1px solid var(--line);border-radius:12px;width:min(1500px,96vw);height:min(940px,94vh);display:flex;flex-direction:column;overflow:hidden}
#chHd{display:flex;align-items:center;gap:12px;padding:10px 14px;border-bottom:1px solid var(--line);flex-wrap:wrap}
#chHd h2{margin:0;font-size:15px}#chHd .sp{flex:1}
#chHd button{font:inherit;font-size:12px;padding:5px 10px;border-radius:6px;background:#0b0e13;border:1px solid var(--line);color:var(--txt);cursor:pointer}
#chHd button[aria-pressed=true]{border-color:var(--b);background:#14223a;color:#fff}
#chX{font-size:16px!important;padding:3px 12px!important}
#chWrap{position:relative;flex:1;min-height:0}#chC{width:100%;height:100%;display:block;cursor:crosshair}
#chTip{position:absolute;display:none;pointer-events:none;background:rgba(11,14,19,.95);border:1px solid var(--line);border-radius:6px;padding:6px 9px;font-size:12px;line-height:1.5;white-space:nowrap}
#chSum{list-style:none;margin:0;padding:8px 14px 10px;border-top:1px solid var(--line);font-size:12px;line-height:1.7;max-height:30%;overflow:auto}
.lg{display:inline-flex;gap:10px;font-size:11px;color:var(--mut)}.lg i{display:inline-block;width:10px;height:10px;border-radius:2px;margin-right:4px;vertical-align:-1px}
.modal{position:fixed;inset:0;background:rgba(0,0,0,.6);display:none;align-items:center;justify-content:center;z-index:5}
.modal.show{display:flex}.box{background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:22px;width:420px;max-width:92vw}
.box h2{margin:0 0 6px;font-size:15px}.box p{color:var(--mut);margin:0 0 14px;font-size:12px}
.box input{width:100%;margin-bottom:10px}.box button{width:100%;background:var(--b);border-color:var(--b);color:#fff}
#err{color:var(--r);margin-bottom:12px;display:none;white-space:pre-wrap}
#fin{--fg1:#2ee6c5;--fg2:#7c5cff;--fw:#ffb547;--fre:#7c5cff;margin-bottom:14px;border-radius:14px;border:1px solid #233049;background:radial-gradient(120% 140% at 0% 0%,#152238 0%,#0f1520 55%,#0d1119 100%);overflow:hidden}
#fin>summary{list-style:none;cursor:pointer;display:flex;align-items:center;gap:14px;padding:12px 16px;flex-wrap:wrap}#fin>summary::-webkit-details-marker{display:none}
#fin>summary:hover{background:rgba(46,230,197,.04)}#fin>summary:focus-visible{outline:2px solid var(--fg1);outline-offset:-2px}
.fin-t{font-size:14px;font-weight:700;letter-spacing:.06em;text-transform:uppercase}.fin-chip{padding:3px 10px;border-radius:999px;font-weight:700}
.fin-chip.up{background:rgba(46,230,197,.14);color:var(--fg1)}.fin-chip.dn{background:rgba(239,83,80,.15);color:var(--r)}.fin-mini{color:var(--mut)}
.fin-arrow{margin-left:auto;transition:transform .25s;color:var(--fg1)}#fin[open] .fin-arrow{transform:rotate(180deg)}
#finBody{padding:4px 16px 16px}
.fin-grid{display:grid;grid-template-columns:repeat(12,minmax(0,1fr));gap:12px}
.fin-c{grid-column:span 4;background:rgba(10,14,22,.65);border:1px solid #1e2a40;border-radius:12px;padding:12px 14px}
.fin-hero{grid-column:span 8}.fin-roi{grid-column:span 4;text-align:center;display:flex;flex-direction:column;align-items:center;justify-content:center;gap:4px}
.fin-wide{grid-column:span 8}.fin-half{grid-column:span 6}.fin-full{grid-column:span 12}.fin-dd .fin-row{justify-content:center;gap:20px}.fin-link{color:var(--fg1);text-decoration:none;font-size:12px}.fin-link:hover{text-decoration:underline}@media(max-width:1000px){.fin-c,.fin-hero,.fin-roi,.fin-wide,.fin-half{grid-column:span 12}}
.fin-h{font-size:11px;text-transform:uppercase;letter-spacing:.07em;color:#9fb0c8;margin-bottom:8px}
.fin-svg{display:block;overflow:visible}.fin-ax{fill:#7c8799;font-size:10px}.fin-lbl{fill:var(--txt);font-size:13px;font-weight:700}
.fin-base{stroke:#3a4457;stroke-dasharray:4 4}.fin-line{fill:none;stroke:var(--fg1);stroke-width:2.5;stroke-linejoin:round}
.fin-jump{stroke:var(--fg1);stroke-dasharray:3 3;opacity:.7}.fin-dot{fill:#0b0e13;stroke:var(--fg1);stroke-width:3}
.fin-leg{display:flex;gap:14px;flex-wrap:wrap;color:#9fb0c8;font-size:11px;margin-top:4px}.fin-leg i{display:inline-block;width:10px;height:10px;border-radius:2px;margin-right:5px;vertical-align:-1px}.fin-leg i.dot{border-radius:50%;border:2px solid var(--fg1);background:transparent}
.fin-ring-bg{fill:none;stroke:#1e2a40;stroke-width:12}.fin-ring{fill:none;stroke:var(--fg1);stroke-width:12;stroke-linecap:round}.fin-ring.neg{stroke:var(--r)}
.fin-ring-v{fill:var(--txt);font-size:22px;font-weight:800}.fin-big{font-size:22px;font-weight:800;color:var(--fg1)}
.fin-bu{fill:var(--fg1)}.fin-bd{fill:var(--r)}.fin-ma{fill:none;stroke:var(--fw);stroke-width:2}
.fin-tempo{display:flex;gap:16px;flex-wrap:wrap;color:#9fb0c8;margin-top:6px}.fin-trend{font-weight:700;padding:0 8px;border-radius:6px}.fin-trend.up{color:var(--fg1);background:rgba(46,230,197,.12)}.fin-trend.dn{color:var(--r);background:rgba(239,83,80,.12)}
.fin-pr{display:grid;grid-template-columns:minmax(70px,auto) minmax(0,1fr) auto;gap:8px;align-items:center;margin:7px 0;color:#9fb0c8}
.fin-pb{height:12px;background:#1a2336;border-radius:6px;overflow:hidden}.fin-pb i{display:block;height:100%;border-radius:6px}.fin-pb i.up{background:linear-gradient(90deg,#1aa58c,var(--fg1))}.fin-pb i.dn{background:linear-gradient(90deg,#a3302e,var(--r))}
.fin-row{display:flex;gap:12px;align-items:center}.fin-don-l{fill:none;stroke:rgba(239,83,80,.55);stroke-width:12}.fin-don-w{fill:none;stroke:var(--fg1);stroke-width:12}.fin-don-v{fill:var(--txt);font-size:18px;font-weight:800}
.fin-flow{display:flex;gap:10px;align-items:stretch}.fin-fl0{flex:0 0 120px;background:linear-gradient(135deg,#2a3550,#1a2336);border-radius:10px;padding:10px;font-size:18px;font-weight:800;display:flex;flex-direction:column;justify-content:center}
.fin-fl0 small,.fin-seg small{display:block;font-size:10px;font-weight:400;color:#e6ecf5;opacity:.85}.fin-fl1{flex:1;display:flex;border-radius:10px;overflow:hidden;min-height:64px}
.fin-seg{padding:8px 10px;color:#0b0e13;display:flex;flex-direction:column;justify-content:center;min-width:0;overflow:hidden}.fin-seg b{font-size:16px}.fin-seg small{color:#0b0e13}
@media(max-width:600px){.fin-flow,.fin-fl1{flex-direction:column}.fin-fl0{flex:none}.fin-seg{flex:none!important}}
.fin-g-bg{fill:none;stroke:#1e2a40;stroke-width:12;stroke-linecap:round}.fin-g{fill:none;stroke:url(#none);stroke:var(--r);stroke-width:12;stroke-linecap:round}.fin-needle{stroke:var(--txt);stroke-width:2.5}
.fin-draw{stroke-dasharray:1;stroke-dashoffset:1;animation:finDraw 1.4s ease-out forwards}@keyframes finDraw{to{stroke-dashoffset:0}}
.fin-fade{opacity:0;animation:finFade 1s .5s ease-out forwards}@keyframes finFade{to{opacity:1}}
.fin-ringa{animation:finRing 1.2s ease-out}@keyframes finRing{from{stroke-dashoffset:var(--c)}to{stroke-dashoffset:var(--o)}}
.fin-grow{transform:scaleY(0);animation:finGrow .6s ease-out forwards}@keyframes finGrow{to{transform:scaleY(1)}}
.fin-w{animation:finW .9s ease-out both}@keyframes finW{from{width:0}}
@media (prefers-reduced-motion:reduce){.fin-draw,.fin-fade,.fin-ringa,.fin-grow,.fin-w{animation:none!important;opacity:1;stroke-dashoffset:0;transform:none}}
#cross{display:none;background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:14px 16px;margin-bottom:14px}
#cross .top{display:flex;flex-wrap:wrap;gap:24px;align-items:flex-end}
#cross .big{font-size:26px;line-height:1.1}#cross .k{color:var(--mut);font-size:11px;text-transform:uppercase;letter-spacing:.06em;margin-bottom:4px}
.meter{height:10px;background:var(--line);border-radius:5px;margin:12px 0 6px;overflow:hidden}.meter i{display:block;height:100%;border-radius:5px}
.warn{color:var(--y)}.rr{display:inline-block;min-width:40px}
#pulseRisk{display:flex;flex-wrap:wrap;gap:8px;margin:0 0 8px;font-variant-numeric:tabular-nums}
.accountsGauge{flex:1.15 1 490px;display:grid;gap:6px}.accountsGauge:empty{display:none}
.gaugeAccount,.gaugeFunding{display:grid;grid-template-columns:1.16fr 1fr 1fr;gap:10px;padding:10px 14px;background:var(--panel);border:1px solid var(--line);border-radius:11px;align-items:center}
.gaugeFunding{flex:1 1 410px;grid-template-columns:repeat(3,1fr)}
#pulseRisk small,.guide{display:block;color:#9daec2;font:12px/1.35 system-ui}
#pulseRisk b{display:block;font-size:15px;margin:3px 0;overflow-wrap:anywhere}
.gaugeMeter{background:#2b3646;height:4px;border-radius:4px;overflow:hidden;margin:5px 0}.gaugeMeter i{display:block;height:100%;background:currentColor}
.guide{margin:8px 0}.guide span{white-space:nowrap;margin-right:10px}.guide i{color:#c990ff}
.profitTrack{position:relative;background:#354256;border-radius:6px;height:5px;margin:9px 0 5px}
.profitTrack em,.profitTrack i{position:absolute;height:100%;border-radius:4px}
.profitTrack i{width:3px;height:11px;top:-3px;transform:translateX(-50%);background:#9dacbf}
.profitTrack .liquid{background:#c990ff}.profitTrack .stop{background:var(--r)}.profitTrack .goal{background:var(--g)}
.profitTrack .spot{width:10px;height:10px;top:-2.5px;background:white;box-shadow:0 0 0 2px #141c28;border-radius:50%}
#tb .sub{color:#a1afc4}#tb .step{font-size:12px;display:block}
#tb td:first-child{min-width:190px}.wrap td{font-variant-numeric:tabular-nums}
@media(max-width:1050px){#tb .cbtn,.pumpJump{margin:1px;padding:5px;font-size:11px}.wrap td,.wrap th{padding:5px;font-size:12px}.wrap th{font-size:10px}}
@media(max-width:920px){.wrap td:nth-child(5):before{content:"Фандинг / 24ч"}.wrap td:nth-child(6):before{content:"До ликв."}
.wrap tr[data-row] td:nth-child(5),.wrap tr.gh td:nth-child(5){grid-column:span 2}
.wrap tr[data-row] td:nth-child(6),.wrap tr.gh td:nth-child(6){grid-column:span 1}
#tb td:first-child{min-width:0}#tb td:last-child{display:flex;gap:5px}#tb td:last-child>*{flex:1;text-align:center;padding:7px 2px;font-size:12px}
#tb td{padding:5px 7px}.wrap tr.gc td:first-child{padding-left:10px}.wrap td:nth-child(5) .sub{display:inline;margin-left:5px}
#cards{grid-template-columns:repeat(2,minmax(0,1fr));gap:5px;margin-bottom:7px}#cards .card{padding:7px}#cards .v{font-size:15px}
#cards .card:first-child{display:none}.gaugeAccount,.gaugeFunding{gap:6px;padding:8px}#pulseRisk small{font-size:11px}#pulseRisk b{font-size:13px}
}
.guide{display:flex;flex-wrap:wrap;gap:3px 0}.guide span{margin-right:8px}
@media(max-width:920px){
.wrap tr.gh{grid-template-columns:repeat(3,minmax(0,1fr));align-items:center}
#tb tr.gh td{padding:5px 6px}
#tb tr.gh td:first-child{grid-column:span 2}
#tb tr.gh td:nth-child(4){grid-column:3;text-align:right}
#tb tr.gh td:nth-child(4):before,#tb tr.gh td:nth-child(2),#tb tr.gh td:nth-child(3),#tb tr.gh td:nth-child(5),#tb tr.gh td:nth-child(6),#tb tr.gh td:last-child{display:none}
#tb tr.gh .tag{display:none}
.guide{font-size:11px}
#tb tr[data-row] td:last-child{padding-top:2px}
#pulseRisk{gap:5px}#pulseRisk small{line-height:1.2}
#pulseRisk .gaugeAccount,#pulseRisk .gaugeFunding{padding:7px;gap:6px;grid-template-columns:1.1fr 1fr 1fr}
#pulseRisk b{font-size:clamp(11px,3.3vw,14px)}
}
.meterBox{border:1px solid var(--line);border-radius:11px;background:var(--panel)}.meterTitle{display:flex;align-items:center;justify-content:space-between;font:12px system-ui;color:#b1c2da;padding:8px 12px 0}
#pulseRisk .meterTitle b{display:inline;font-size:13px;color:var(--txt)}#pulseRisk .gaugeAccount{border:none;grid-template-columns:repeat(3,minmax(0,1fr));gap:7px;padding:8px 12px;align-items:start}
#pulseRisk .gaugeAccount small{overflow-wrap:anywhere}.capitalBlue{color:#69b8ff}.meterHelp{font:13px/1.5 system-ui;color:#bac6d8}
#pulseRisk .gaugeFunding{align-self:start}#pulseRisk .accountsGauge{grid-template-columns:repeat(auto-fit,minmax(min(100%,405px),1fr));flex-basis:100%}#pulseRisk .gaugeFunding>div{display:flex;flex-wrap:wrap;column-gap:8px;align-items:baseline}
@media(max-width:520px){#pulseRisk .gaugeAccount{padding:7px;gap:6px}.meterTitle{padding:7px 7px 0}#pulseRisk .gaugeAccount small{font-size:10.5px}}
.stressPick{display:block;color:#b9c9de;font:13px system-ui;margin:6px 0}.reserveGrid{border-top:1px solid var(--line);display:grid;grid-template-columns:repeat(3,minmax(0,1fr));padding:9px 12px;gap:7px;background:#1a293a66;border-radius:0 0 11px 11px}.reserveWarn{font:600 12px system-ui;padding:6px 10px}.reserveGrid small{overflow-wrap:anywhere}.meterTitle{flex-wrap:wrap;gap:4px}
@media(max-width:520px){.reserveGrid{padding:7px;gap:6px}.stressPick{font-size:11px}}
</style></head><body>
<header><h1>BITUNIX ▸ ПОЗИЦИИ</h1><nav class="tabs"><a href="./" aria-current="page">Позиции</a><a href="money">Деньги</a><a href="accounts">+ Счёт</a></nav><span id="st"><span class="dot"></span>—</span><span class="sp"></span>
<label class="m">обновление <select id="iv"><option value="2000">2с</option><option value="3000" selected>3с</option><option value="5000">5с</option><option value="10000">10с</option></select></label>
<button id="lo">Сменить ключи</button></header>
<main>
<div id="err"></div>
<details id="fin" hidden><summary id="finSum">Финансовый отчёт</summary><div id="finBody"></div></details>

<select id="portfolioAccount" hidden aria-label="Счёт Bitunix"></select><div id="roomNote" style="line-height:1.6;margin:10px 0"></div><div class="cards" id="cards"></div>
<label class="stressPick">После исполнения всех лимиток ещё <select id="shockChoice"><option value="10">10%</option><option value="25" selected>25%</option><option value="50">50%</option></select> против позиций · USDT</label><section id="pulseRisk"></section><details id="extras"><summary>Как читать шкалы · риски и фандинг</summary>
<p class="meterHelp">Занято — маржа позиций и заявок / текущий капитал. Просадка — плавающий убыток / баланс до открытого PnL. Риск ликвидации — коэффициент кросс-маржи Bitunix либо оценка по ценам ликвидации. Порог 100%. Запас в USDT — оценка дополнительного убытка, не сумма для долива. Свободно — доступная маржа с учётом PnL кросса. Средства счетов раздельны. Резерв заявок уже вычтен из свободной маржи. «Все против» — оценка для текущих позиций. «После доливов» — сколько дополнительного движения выдержит счёт после исполнения заявок. Сценарий предполагает исполнение всех открывающих лимиток кросса до крайней цены по каждой монете и движение ещё на выбранный процент. Встречные стороны считаются раздельно без зачёта хеджа. Поддерживающая маржа рассчитана по ступеням на больший из начального и стрессового объёмов. Без комиссий, фандинга, проскальзывания и условных заявок вне списка активных. Это оценка, а не цена ликвидации биржи. Субаккаунт не покрывает убытки основного.</p><section id="cross"></section><div class="cards" id="extraCards"></div></details>
<dialog id="positionDetails" aria-labelledby="detailTitle"><form method="dialog"><button class="cbtn" aria-label="Закрыть">Закрыть ×</button></form><h3 id="detailTitle"></h3><div id="detailData"></div></dialog>
<div class="guide"><span>← Убыток · Прибыль →</span><span>│ Вход</span><span style="color:white">● Сейчас</span><span><i>┃</i> Ликвидация</span><span class="r">┃ Стоп</span><span class="g">┃ Тейк</span> · Суммы в USDT</div><div class="wrap"><table><thead><tr>
<th>Позиция · счёт</th><th>Объём, USDT</th><th>Вход</th><th>PnL · ход</th><th>Фандинг / 24ч</th><th>До ликв.</th><th>Действия</th>
</tr></thead><tbody id="tb"><tr><td colspan="7" class="empty">Загрузка…</td></tr></tbody></table></div>
</main>
<div id="chm"><div id="chBox" role="dialog" aria-label="График монеты">
<div id="chHd"><h2 id="chT">—</h2><span class="m" id="chSrc"></span><span class="sp"></span>
<span class="lg"><span><i style="background:linear-gradient(90deg,#5028aa,#e63c8c,#ff8c28,#fff05a)"></i>ликвидации</span><span><i style="background:#ffaa3c"></i>шортов</span><span><i style="background:#b478ff"></i>лонгов</span><span><i style="background:#26c281"></i>покупка</span><span><i style="background:#ef5350"></i>продажа</span></span>
<span id="chTf"><button data-tf="15m">15м</button> <button data-tf="1h">1ч</button> <button data-tf="4h">4ч</button></span>
<button id="chLq">Ликвидации</button><button id="chOb">Стакан</button><button id="chX" aria-label="Закрыть">×</button></div>
<div id="chWrap"><canvas id="chC"></canvas><div id="chTip"></div></div>
<ul id="chSum"></ul></div></div>
<div class="modal" id="km"><form class="box" id="kf">
<h2>Ключи Bitunix API</h2>
<p>Создай ключ с правом <b>только чтения</b>. Ключи уходят только в этот локальный процесс и в Bitunix, на диск не пишутся.</p>
<input id="ka" placeholder="API Key" autocomplete="off" required>
<input id="ks" placeholder="Secret Key" type="password" autocomplete="off" required>
<button>Подключить</button></form></div>
<script>
const $=s=>document.querySelector(s);let timer=null;
const dp=v=>{v=Math.abs(v);return v>=1000?2:v>=1?4:v>=0.01?5:7};
const px=v=>v==null||!isFinite(v)?'—':Number(v).toLocaleString('en-US',{maximumFractionDigits:dp(v),minimumFractionDigits:Math.min(2,dp(v))});
const usd=(v,s)=>v==null||!isFinite(v)?'—':(s&&v>0?'+':'')+Number(v).toLocaleString('en-US',{minimumFractionDigits:2,maximumFractionDigits:2});
const pc=(v,s)=>v==null||!isFinite(v)?'—':(s&&v>0?'+':'')+v.toFixed(2)+'%';
const cl=v=>v>0?'g':v<0?'r':'m';
const ago=ms=>{if(!ms)return'—';const m=Math.floor((Date.now()-ms)/60000);return m<60?m+'м':m<1440?Math.floor(m/60)+'ч '+m%60+'м':Math.floor(m/1440)+'д '+Math.floor(m%1440/60)+'ч'};
const lc=v=>v==null?'m':v<5?'r':v<15?'y':'g';
// ================= ФИНАНСОВЫЙ ОТЧЁТ (раскрывающаяся вкладка, инфографика) =================
const FIN={open:false,S:null,L:null,H:[],drawn:false};
try{FIN.open=localStorage.getItem('fin-open')==='1'}catch(e){}
const RM=matchMedia('(prefers-reduced-motion: reduce)').matches;
const fk=v=>{if(v==null||!isFinite(v))return '—';const a=Math.abs(v),s=v<0?'−':'';return s+(a>=1e6?(a/1e6).toFixed(2)+'M':a>=1e4?(a/1e3).toFixed(1)+'K':a>=1e3?(a/1e3).toFixed(2)+'K':a.toFixed(0))};
const sg=v=>(v>0?'+':'')+fk(v);
const dkey=t=>{const d=new Date(+t);return d.getFullYear()+'-'+String(d.getMonth()+1).padStart(2,'0')+'-'+String(d.getDate()).padStart(2,'0')};
async function loadRes(){
  try{const [m,h]=await Promise.all([fetch('api/money').then(r=>r.json()),fetch('api/history?since=2025-01-01&side=ALL').then(r=>r.json()).catch(()=>null)]);
    const S=m.summary;if(!S||!S.ok){$('#fin').hidden=true;return}FIN.S=S;FIN.L=m.ledger;FIN.H=h&&h.ok?h.rows:FIN.H;
    const el=$('#fin');el.hidden=false;if(FIN.open&&!el.open)el.open=true;finHead();if(el.open)finBody(!FIN.drawn);
  }catch(e){}}
function finData(){const S=FIN.S,st=S.settings,t0=new Date(st.start_date+'T00:00:00').getTime(),now=Date.now();
  const tr=FIN.H.filter(r=>+r.mtime>=t0).sort((a,b)=>+a.mtime-+b.mtime);let cap=st.start_balance;const pts=[[t0,cap]];
  for(const r of tr){cap+=r.pnl;pts.push([+r.mtime,cap])}
  const nowV=st.start_balance+S.profit_mtm;   // капитал по эквити (выводы добавлены обратно)
  const days=[];for(let i=29;i>=0;i--){const d=new Date(now);d.setHours(0,0,0,0);d.setDate(d.getDate()-i);days.push({k:dkey(d),t:d.getTime(),v:0,n:0})}
  const dm=new Map(days.map(d=>[d.k,d]));for(const r of FIN.H){const d=dm.get(dkey(r.mtime));if(d){d.v+=r.pnl;d.n++}}
  const avg=(a,b)=>{const s=days.slice(a,b);return s.reduce((x,d)=>x+d.v,0)/s.length};
  const wins=tr.filter(r=>r.pnl>0),loss=tr.filter(r=>r.pnl<=0);
  return {st,t0,now,tr,pts,nowV,days,a7:avg(23,30),a7p:avg(16,23),a30:avg(0,30),wins,loss,gw:wins.reduce((a,r)=>a+r.pnl,0),gl:loss.reduce((a,r)=>a+r.pnl,0)}}
function spark(pts,w,h){if(pts.length<2)return '';const t0=pts[0][0],t1=pts[pts.length-1][0],vs=pts.map(p=>p[1]),lo=Math.min(...vs),hi=Math.max(...vs)||1;
  const X=t=>(t-t0)/(t1-t0||1)*w,Y=v=>h-2-(v-lo)/((hi-lo)||1)*(h-4);return `<svg width="${w}" height="${h}" viewBox="0 0 ${w} ${h}" aria-hidden="true"><path d="${pts.map((p,i)=>(i?'L':'M')+X(p[0]).toFixed(1)+' '+Y(p[1]).toFixed(1)).join('')}" fill="none" stroke="var(--fg1)" stroke-width="2"/></svg>`}
function finHead(){const S=FIN.S,D=finData();
  $('#finSum').innerHTML=`<span class="fin-t">Финансовый отчёт</span><span class="fin-chip ${S.profit_mtm>=0?'up':'dn'}">${sg(S.profit_mtm)} · ${S.roi==null?'':(S.roi>0?'+':'')+S.roi.toFixed(1)+'%'}</span>
   <span class="fin-mini">неделя <b class="${S.realized.week.pnl>=0?'g':'r'}">${sg(S.realized.week.pnl)}</span></span>${spark(D.pts.concat([[D.now,D.nowV]]),120,26)}<span class="fin-arrow" aria-hidden="true">▾</span>`}
function countUp(el,to,fmt,ms=900){if(RM){el.textContent=fmt(to);return}const t0=performance.now();const f=t=>{const k=Math.min(1,(t-t0)/ms),e=1-Math.pow(1-k,3);el.textContent=fmt(to*e);if(k<1)requestAnimationFrame(f)};requestAnimationFrame(f)}
function finBody(anim){const S=FIN.S,D=finData(),st=D.st,box=$('#finBody');FIN.drawn=true;
  const W=Math.max(320,box.clientWidth||900);
  // 1) рост капитала
  const gw=Math.max(300,Math.min(W*0.62,880)),gh=230,P=D.pts.concat([[D.now,D.pts[D.pts.length-1][1]]]);
  const vs=P.map(p=>p[1]).concat([D.nowV,st.start_balance]);let lo=Math.min(...vs),hi=Math.max(...vs);const pd=(hi-lo)*0.12||st.start_balance*0.05;lo-=pd;hi+=pd;
  const t0=D.t0,t1=D.now,X=t=>40+(t-t0)/(t1-t0||1)*(gw-120),Y=v=>12+(hi-v)/(hi-lo)*(gh-40);
  const line=P.map((p,i)=>(i?'L':'M')+X(p[0]).toFixed(1)+' '+Y(p[1]).toFixed(1)).join('');
  const area=line+`L${X(t1).toFixed(1)} ${(gh-28)}L${X(t0).toFixed(1)} ${(gh-28)}Z`;
  const wds=(FIN.L&&FIN.L.withdrawals||[]).filter(w=>w.date>=st.start_date).map(w=>{const x=X(new Date(w.date+'T12:00:00').getTime());return `<g><path d="M${x} ${gh-28}l-5 -9h10z" fill="var(--fw)"/><title>вывод ${esc(w.date)}: ${usd(w.amount)}</title></g>`}).join('');
  const days=Math.max(1,(t1-t0)/864e5),dayRate=S.profit_mtm/days;
  const ticks=[0,0.25,0.5,0.75,1].map(k=>{const t=t0+(t1-t0)*k,d=new Date(t);return `<text x="${X(t)}" y="${gh-8}" text-anchor="middle" class="fin-ax">${String(d.getDate()).padStart(2,'0')}.${String(d.getMonth()+1).padStart(2,'0')}</text>`}).join('');
  const growth=`<svg class="fin-svg" viewBox="0 0 ${gw} ${gh}" width="100%" height="${gh}" role="img" aria-label="Рост капитала">
    <defs><linearGradient id="fg" x1="0" y1="0" x2="0" y2="1"><stop offset="0" stop-color="var(--fg1)" stop-opacity=".45"/><stop offset="1" stop-color="var(--fg1)" stop-opacity="0"/></linearGradient></defs>
    <line x1="40" x2="${gw-80}" y1="${Y(st.start_balance)}" y2="${Y(st.start_balance)}" class="fin-base"/><text x="44" y="${Y(st.start_balance)-6}" class="fin-ax">старт ${fk(st.start_balance)}</text>
    <path d="${area}" fill="url(#fg)" class="${anim?'fin-fade':''}"/><path d="${line}" class="fin-line ${anim?'fin-draw':''}" pathLength="1"/>
    <line x1="${X(t1)}" x2="${X(t1)}" y1="${Y(P[P.length-1][1])}" y2="${Y(D.nowV)}" class="fin-jump"/>
    <circle cx="${X(t1)}" cy="${Y(D.nowV)}" r="6" class="fin-dot"/><text x="${X(t1)+10}" y="${Y(D.nowV)+4}" class="fin-lbl">${fk(D.nowV)}</text>
    <text x="${X(t1)+10}" y="${Y(P[P.length-1][1])+16}" class="fin-ax">закрыто ${fk(P[P.length-1][1])}</text>${wds}${ticks}</svg>`;
  // 2) кольцо доходности
  const roi=S.roi||0,rr=54,C=2*Math.PI*rr,frac=Math.max(0,Math.min(1,Math.abs(roi)/100));
  const ring=`<svg viewBox="0 0 140 140" width="150" height="150" role="img" aria-label="Доходность ${roi.toFixed(1)}%"><circle cx="70" cy="70" r="${rr}" class="fin-ring-bg"/>
    <circle cx="70" cy="70" r="${rr}" class="fin-ring ${roi<0?'neg':''} ${anim?'fin-ringa':''}" stroke-dasharray="${C}" stroke-dashoffset="${C*(1-frac)}" style="--c:${C};--o:${C*(1-frac)}" transform="rotate(-90 70 70)"/>
    <text x="70" y="68" text-anchor="middle" class="fin-ring-v" id="finRoi">0%</text><text x="70" y="88" text-anchor="middle" class="fin-ax">с ${esc(st.start_date.slice(5).split('-').reverse().join('.'))}</text></svg>`;
  // 3) темп: прибыль по дням + средняя за 7 дней
  const tw=Math.max(300,Math.min(W*0.62,880)),th=170,dd=D.days,mx=Math.max(1,...dd.map(d=>Math.abs(d.v))),bw=(tw-60)/dd.length,z=th/2;
  const bars=dd.map((d,i)=>{const h=Math.abs(d.v)/mx*(th/2-16),x=40+i*bw;return `<rect x="${x+1}" width="${Math.max(1,bw-2)}" y="${d.v>=0?z-h:z}" height="${Math.max(d.n?1:0,h)}" rx="2" class="${d.v>=0?'fin-bu':'fin-bd'} ${anim?'fin-grow':''}" style="animation-delay:${i*18}ms;transform-origin:${x+bw/2}px ${z}px"><title>${esc(d.k)}: ${usd(d.v,1)} · сделок ${d.n}</title></rect>`}).join('');
  const ma=dd.map((d,i)=>{const s=dd.slice(Math.max(0,i-6),i+1);return s.reduce((a,x)=>a+x.v,0)/s.length});
  const mal=ma.map((v,i)=>(i?'L':'M')+(40+i*bw+bw/2).toFixed(1)+' '+(z-v/mx*(th/2-16)).toFixed(1)).join('');
  const tempo=`<svg class="fin-svg" viewBox="0 0 ${tw} ${th}" width="100%" height="${th}" role="img" aria-label="Прибыль по дням"><line x1="40" x2="${tw-20}" y1="${z}" y2="${z}" class="fin-base"/>${bars}
    <path d="${mal}" class="fin-ma ${anim?'fin-draw':''}" pathLength="1"/><text x="2" y="14" class="fin-ax">${fk(mx)}</text><text x="2" y="${th-18}" class="fin-ax">−${fk(mx)}</text>
    <text x="40" y="${th-2}" class="fin-ax">${dd[0].k.slice(5).split('-').reverse().join('.')}</text><text x="${tw-20}" y="${th-2}" text-anchor="end" class="fin-ax">сегодня</text></svg>`;
  const tchg=D.a7p?((D.a7-D.a7p)/Math.abs(D.a7p))*100:null;
  // 4) периоды
  const per=[['Сутки',S.realized.day.pnl],['Неделя',S.realized.week.pnl],['Месяц',S.realized.month.pnl],['С начала',S.realized.start.pnl],['С начала по эквити',S.profit_mtm]];
  const pm=Math.max(1,...per.map(p=>Math.abs(p[1])));
  const perH=per.map(([k,v],i)=>`<div class="fin-pr"><span>${k}</span><div class="fin-pb"><i class="${v>=0?'up':'dn'} ${anim?'fin-w':''}" style="width:${Math.abs(v)/pm*100}%;animation-delay:${i*90}ms"></i></div><b class="${v>=0?'g':'r'}">${sg(v)}</b></div>`).join('');
  // 5) винрейт
  const n=D.tr.length,wr=n?D.wins.length/n:0,dr=40,DC=2*Math.PI*dr;
  const donut=`<svg viewBox="0 0 110 110" width="110" height="110" role="img" aria-label="Прибыльных сделок ${Math.round(wr*100)}%"><circle cx="55" cy="55" r="${dr}" class="fin-don-l"/>
    <circle cx="55" cy="55" r="${dr}" class="fin-don-w ${anim?'fin-ringa':''}" stroke-dasharray="${DC}" stroke-dashoffset="${DC*(1-wr)}" style="--c:${DC};--o:${DC*(1-wr)}" transform="rotate(-90 55 55)"/>
    <text x="55" y="58" text-anchor="middle" class="fin-don-v">${Math.round(wr*100)}%</text><text x="55" y="74" text-anchor="middle" class="fin-ax">${n} сделок</text></svg>`;
  const aw=D.wins.length?D.gw/D.wins.length:0,al=D.loss.length?-D.gl/D.loss.length:0,am=Math.max(1,aw,al);
  const avgH=`<div class="fin-pr"><span>ср. плюс</span><div class="fin-pb"><i class="up ${anim?'fin-w':''}" style="width:${aw/am*100}%"></i></div><b class="g">${sg(aw)}</b></div>
    <div class="fin-pr"><span>ср. минус</span><div class="fin-pb"><i class="dn ${anim?'fin-w':''}" style="width:${al/am*100}%"></i></div><b class="r">${al?'−'+fk(al):'0'}</b></div>`;
  // 6) поток распределения
  const dist=S.distributable,re=S.reinvest,ps=S.participants||[];const pal=['var(--fg2)','var(--fw)','#ff7aa8','#5ad1ff'];
  const flow=dist>0?`<div class="fin-flow"><div class="fin-fl0">${fk(dist)}<small>к распределению</small></div><div class="fin-fl1">
      <div class="fin-seg" style="flex:${re};background:var(--fre)"><b>${fk(re)}</b><small>реинвест ${st.reinvest_pct}%</small></div>
      ${ps.map((p,i)=>`<div class="fin-seg" style="flex:${Math.max(0.0001,p.accrued)};background:${pal[(i+1)%pal.length]}"><b>${fk(p.accrued)}</b><small>${esc(p.name)} · доступно ${fk(p.available)}</small></div>`).join('')}</div></div>`
    :`<div class="m">Распределять пока нечего: консервативная прибыль ${usd(S.profit_cons,1)}</div>`;
  // 7) просадка
  const ddp=Math.min(30,Math.abs(S.drawdown_pct||0)),ang=Math.PI*(ddp/30);
  const gx=70+50*Math.cos(Math.PI-ang),gy=70-50*Math.sin(Math.PI-ang);
  const gauge=`<svg viewBox="0 0 140 84" width="150" height="90" role="img" aria-label="Просадка ${(S.drawdown_pct||0).toFixed(1)}%"><path d="M20 70A50 50 0 0 1 120 70" class="fin-g-bg"/>
    <path d="M20 70A50 50 0 0 1 120 70" class="fin-g" pathLength="30" stroke-dasharray="${Math.max(0.3,ddp)} 30"/><text x="14" y="82" class="fin-ax">0%</text><text x="126" y="82" text-anchor="end" class="fin-ax">−30%</text><line x1="70" y1="70" x2="${gx.toFixed(1)}" y2="${gy.toFixed(1)}" class="fin-needle"/><circle cx="70" cy="70" r="4" fill="var(--txt)"/>
    </svg>`;
  box.innerHTML=`<div class="fin-grid">
    <div class="fin-c fin-hero"><div class="fin-h">Капитал: рост от старта</div>${growth}
      <div class="fin-leg"><span><i style="background:var(--fg1)"></i>капитал по закрытым сделкам</span><span><i class="dot"></i>сейчас по эквити (с плавающим PnL ${sg(S.upnl)})</span><span><i style="background:var(--fw)"></i>выводы</span></div></div>
    <div class="fin-c fin-roi"><div class="fin-h">Доходность</div>${ring}<div class="fin-big" id="finProfit">0</div><div class="m">${fk(st.start_balance)} → ${fk(D.nowV)} · ≈ ${sg(dayRate)} в день</div></div>
    <div class="fin-c fin-wide"><div class="fin-h">Темп: прибыль по дням, 30 дней <span class="m">· линия — средняя за 7 дней</span></div>${tempo}
      <div class="fin-tempo"><span>за 7 дней <b class="${D.a7>=0?'g':'r'}">${sg(D.a7)}</b>/день</span><span>прошлые 7 <b>${sg(D.a7p)}</b>/день</span>${tchg!=null?`<span class="fin-trend ${tchg>=0?'up':'dn'}">${tchg>=0?'▲':'▼'} ${Math.abs(tchg).toFixed(0)}%</span>`:''}<span>за 30 дней <b>${sg(D.a30)}</b>/день</span></div></div>
    <div class="fin-c"><div class="fin-h">Периоды</div>${perH}</div>
    <div class="fin-c fin-half fin-wr"><div class="fin-h">Сделки с ${esc(st.start_date.slice(5).split('-').reverse().join('.'))}</div><div class="fin-row">${donut}<div style="flex:1">${avgH}</div></div></div>
    <div class="fin-c fin-half fin-dd"><div class="fin-h">Просадка от пика</div><div class="fin-row">${gauge}<div><div class="fin-big ${S.drawdown<0?'r':''}" style="color:${S.drawdown<0?'var(--r)':'var(--fg1)'}">${(S.drawdown_pct||0).toFixed(1)}%</div><div class="m">${S.drawdown<0?usd(S.drawdown,1)+' от максимума прибыли':'прибыль на максимуме'}</div><a class="fin-link" href="money">бухгалтерия →</a></div></div></div>
    <div class="fin-c fin-full"><div class="fin-h">Куда идёт прибыль</div>${flow}</div>
  </div>`;
  countUp($('#finRoi'),roi,v=>(v>0?'+':'')+v.toFixed(1)+'%');countUp($('#finProfit'),S.profit_mtm,v=>sg(v)+' USDT');
}
$('#fin').addEventListener('toggle',()=>{FIN.open=$('#fin').open;try{localStorage.setItem('fin-open',FIN.open?'1':'0')}catch(e){}if(FIN.open&&FIN.S)finBody(true)});
new ResizeObserver(()=>{const w=$('#fin').clientWidth;if(Math.abs(w-(FIN.w||0))<40)return;FIN.w=w;if($('#fin').open&&FIN.S&&FIN.drawn)finBody(false)}).observe($('#fin'));
loadRes();setInterval(loadRes,60000);

function renderCross(c){
  const el=$('#cross');
  if(!c||!c.positions){el.style.display='none';return}
  el.style.display='block';
  const k=(l,v,cls='',big)=>`<div><div class="k">${l}</div><div class="${big?'big ':''}${cls}">${v}</div></div>`;
  if(c.no_liq){el.innerHTML=`<div class="top">${k('Кросс · запас до ликвидации','нет оценки','g',1)}${k('Кросс-эквити',usd(c.equity)+' USDT')}${k('Нереализ. PnL кросса',usd(c.upnl,1),cl(c.upnl))}</div><div class="sub">Нет цены ликвидации для оценки.</div>${eqLine(c)}`;return}
  const used=c.bitunix_ratio??c.risk_ratio??0, remaining=100-used, col=used>=80?'var(--r)':used>=50?'var(--y)':'var(--g)';
  el.innerHTML=`<div class="top">
   ${k('Кросс · запас до ликвидации счёта',usd(c.bitunix_buffer??c.buffer)+' USDT',remaining<10?'r':remaining<30?'y':'g',1)}
   ${k('До порога риска, п.п.',remaining.toFixed(2),remaining<10?'r':remaining<30?'y':'g',1)}
   ${k('Ближайшая к ликвидации',`${esc(c.worst_symbol)} · ${pc(c.worst_liq_dist)} хода цены`,lc(c.worst_liq_dist))}
   ${k('Кросс-эквити',usd(c.equity))}
   ${k('Поддерж. маржа ≈',usd(c.equity*used/100))}
   ${k('Нереализ. PnL кросса',usd(c.upnl,1),cl(c.upnl))}
  </div>
  <div class="meter" title="Доля эквити, которую занимает поддерживающая маржа. 100% = ликвидация"><i style="width:${Math.min(100,Math.max(1,used)).toFixed(1)}%;background:${col}"></i></div>
  <div class="top" style="margin-top:12px">
   ${c.all_move_pct!=null?k('Если ВСЕ позиции пойдут против',`+${c.all_move_pct.toFixed(0)}% одновременно`,c.all_move_pct<20?'r':c.all_move_pct<40?'y':'g'):''}
   ${c.bitunix_ratio!=null?k('Коэфф. маржи Bitunix',`${c.bitunix_ratio.toFixed(2)}% · запас ${usd(c.bitunix_buffer)}`):''}
   ${c.fund_day!=null?k('Фандинг съедает в сутки',`${usd(c.fund_day,1)}${c.fund_days_left?` · запаса на ${Math.round(c.fund_days_left)} дн.`:''}`,cl(c.fund_day)):''}
  </div>
  <div class="sub">Коэффициент риска ликвидации ${pc(used)} из 100%. При 100% Bitunix ликвидирует кросс-позиции. Запас = сколько USDT убытка выдержит счёт при текущих ценах.</div>
  ${eqLine(c)}`}
function eqLine(c){
  return `<div class="sub" style="margin-top:6px">Эквити ${usd(c.equity)} = свободно ${usd(c.available)} + в лимитках ${usd(c.frozen)} + маржа позиций ${usd(c.margin)} ${c.upnl<0?'−':'+'} PnL ${usd(Math.abs(c.upnl))}${c.bonus?` · в т.ч. бонус ${usd(c.bonus)}`:''} · реальное плечо счёта ${c.leverage!=null?c.leverage.toFixed(2)+'x':'—'}</div>`}
// Риск: убыток при срабатывании стопа (красный). Если стоп уже в плюсе — «зафиксировано» (зелёный).
// Цель: прибыль на тейке (зелёный). Обе строки одного веса.
// фандинг: ставка (красная, если против позиции), платёж на ближайшей выплате, таймер, в сутки
function fundTimer(t){if(!t||!isFinite(t))return '';const s=Math.max(0,Math.round((t-Date.now())/1000));const h=Math.floor(s/3600),m=Math.floor(s%3600/60);return 'через '+(h?h+'ч ':'')+m+'м'}
function fundCell(r){const tot=r.funding!=null&&r.funding!==0?`<b class="${cl(r.funding)}" style="display:block" title="Сумма фандинга по позиции с открытия (Bitunix)">${r.funding<0?'уплачено':'получено'} всего ${usd(Math.abs(r.funding))}</b>`:'';
  if(r.fund_rate==null)return tot||'<span class="m">—</span>';const bad=r.fund_pay<0;
  return `${tot}<span class="${bad?'r':'g'}" title="${bad?'платишь':'получаешь'} · интервал ${r.fund_int||'?'}ч">${(r.fund_rate*100).toFixed(4)}%</span><span class="sub ${cl(r.fund_pay)}">${usd(r.fund_pay,1)} ${fundTimer(r.fund_next)}</span><span class="sub ${cl(r.fund_day)}">${usd(r.fund_day,1)} / сутки</span>`}
function riskCell(r){
  const risk=r.risk==null?'<span class="m">риск: нет стопа</span>'
    : r.risk<0?`<span class="r">риск ${usd(r.risk)}</span>`
    : `<span class="g" title="Стоп переставлен в безубыток или в плюс">стоп в плюсе ${usd(r.risk,1)}</span>`;
  const goal=r.reward==null?'<span class="m">цель: нет тейка</span>'
    : `<span class="${r.reward>0?'g':'r'}">цель ${usd(r.reward,1)}</span>`;
  return `<div>${risk}</div><div>${goal}</div>`}
const esc=v=>String(v??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const finite=Number.isFinite;
function profitTrack(r){
  if(!(r.mark>0&&r.entry>0)||r.validMark===false)return '';
  const sign=r.side==='SHORT'?-1:1;
  const offset=x=>sign*Math.sign(x-r.entry)*Math.sqrt(Math.abs(x-r.entry));
  const pts=[r.entry,r.mark,r.sl,r.tp,r.liq].filter(x=>x>0).map(offset);
  const lo=Math.min(...pts),hi=Math.max(...pts);
  const at=x=>hi===lo?50:50+46*offset(x)/Math.max(Math.abs(lo),hi);
  const mid=at(r.entry),now=at(r.mark);
  const pin=(x,k,label)=>x>0?`<i class="${k}" title="${label}" style="left:${at(x)}%"></i>`:'';
  return `<div class="profitTrack" role="img" aria-label="Ход позиции ${pc(r.move_pct,1)}. Прибыль справа, убыток слева">
  <em style="left:${Math.min(mid,now)}%;width:${Math.abs(now-mid)}%;background:var(--${now>=mid?'g':'r'})"></em>
  ${pin(r.liq,'liquid','Ликвидация')}${pin(r.sl,'stop','Стоп')}${pin(r.tp,'goal','Тейк')}${pin(r.entry,'start','Вход')}${pin(r.mark,'spot','Сейчас')}</div>`
}
function fundMini(rows){
  const valid=rows.every(r=>finite(r.fund_day)&&finite(r.fund_pay));
  if(!valid)return '<span class="m">—</span>';
  const sum=k=>rows.reduce((s,r)=>s+r[k],0),v=sum('fund_day'),p=sum('fund_pay');
  return `<b class="${cl(v)}">${usd(v,1)}</b><span class="sub" title="Ближайшие платежи · ${fundTimer(rows[0].fund_next)}">след. ${usd(p,1)}</span>`
}
let shockPct='25';
$('#shockChoice').onchange=e=>{shockPct=e.target.value;if(LASTD)$('#pulseRisk').innerHTML=gaugeStrip(LASTD)};
function gaugeStrip(d){
  const list=d.accounts||{[d.rows[0]?.acct||1]:d},rows=d.rows;
  const cards=(k,v,c='',note='')=>`<div><small>${k}</small><b class="${c}">${v}</b><small>${note}</small></div>`;
  const risks=Object.entries(list).map(([id,a])=>{
    const c=a.cross,m=a.meters;
    if(!m||!c)return '<div class="m">Счёт №'+id+' · нет данных о балансе</div>';
    const ratio=c.positions?(c.bitunix_ratio??c.risk_ratio):null;
    const buf=c.bitunix_buffer??c.buffer;
    const meter=(name,val,color,note)=>cards(name,finite(val)?pc(val):'—',finite(val)?color:'m',
      '<div class="gaugeMeter '+color+'"><i style="width:'+(finite(val)?Math.min(100,Math.max(0,val)):0)+'%"></i></div>'+note);
    const dist=c.worst_liq_dist;
    const stress=finite(buf)&&finite(c.all_move_pct),z=a.stress;
    const projected=n=>!finite(n)?'—':n<=0?'Дефицит '+usd(-n):'≈ '+usd(n);
    const color=n=>!finite(n)?'m':n<=0?'r':n<m.free*.2?'y':'';
    const shock=z?.shocks?.[shockPct];
    const warning=z?.after<=0&&finite(z?.after)?'Лимитки исчерпывают расчётный запас':finite(shock)&&shock<=0?'В этом сценарии запас исчерпан':'';
    const limitText=z?.above100?'>100%':finite(z?.limit)?'≈ '+pc(z.limit):'—';
    return `<div class="meterBox"><div class="meterTitle"><strong>Счёт №${id}</strong><span>Свободно в кроссе <b>${usd(m.free)} USDT</b></span></div>
    <div class="gaugeAccount">
    ${meter('Занято',m.usage,'capitalBlue',usd(m.locked+m.orders)+' USDT')}
    ${meter('Просадка',m.draw,m.loss>0?'y':'m',m.loss>0?'−'+usd(m.loss)+' USDT':'Нет убытка')}
    ${meter('Риск ликв.',ratio,ratio==null?'m':ratio>=80?'r':ratio>=50?'y':'g',!c.positions?'Нет кросса':finite(buf)?'Запас ≈ '+usd(buf):'Нет оценки')}
    ${c.positions?cards('Ближе к ликв.',finite(dist)?esc(c.worst_symbol.replace(/USDT$/,''))+' · '+pc(dist):'—',lc(dist),''):''}
    ${c.positions?cards('Все против',stress?'≈ '+pc(c.all_move_pct):'—',stress?lc(c.all_move_pct):'m',''):''}
    ${c.positions?cards('После доливов',limitText,lc(z?.limit),'Ход до порога'):''}
    </div><div class="reserveGrid">
    ${cards('В заявках',usd(m.orders),'capitalBlue',z?z.count+' на вход · '+usd(z.added)+' объёма':'Нет разбивки')}
    ${cards('Запас после входов',projected(z?.after),color(z?.after),'До ликвидации')}
    ${cards('Ещё '+shockPct+'% против',projected(shock),color(shock),'Остаток запаса')}
    </div>${warning?'<div class="reserveWarn r">'+warning+'</div>':!z||((c.positions||m.orders)&&!finite(z.after))?'<div class="reserveWarn y">Неполные данные · сценарий недоступен</div>':''}</div>`;
  }).join('');
  const ready=rows.length&&rows.every(r=>finite(r.fund_day)),day=ready?rows.reduce((s,r)=>s+r.fund_day,0):null;
  const next=rows.filter(r=>finite(r.fund_next)&&r.fund_next>Date.now()).sort((a,b)=>a.fund_next-b.fund_next)[0]?.fund_next;
  const pay=ready&&next?rows.filter(r=>r.fund_next===next).reduce((s,r)=>s+r.fund_pay,0):null;
  return `<div class="accountsGauge">${risks}</div>`+(rows.length?`<div class="gaugeFunding">
  ${cards('Фандинг · 24 ч',usd(day,1),cl(day),'При текущих ставках')}
  ${cards('Ближайший платёж',usd(pay,1),cl(pay),next?fundTimer(next):'Время неизвестно')}
  ${cards('С открытия',usd(d.totals.fund_paid,1),cl(d.totals.fund_paid),'По открытым позициям')}</div>`:'')
}
function roomText(r){
  const label=r.acct?'Счёт №'+r.acct+' · ':'';
  if(r.room==null)return '<span class="sub">'+label+'Долив — нет данных</span>';
  return `<span class="sub">${label}лимит ${usd(r.cap)} USDT</span>
  <span class="sub">Занято ${usd(r.used)} · заявки ${usd(r.held)}</span>
  <b class="${r.room<=0?'r':r.room<r.cap*.2?'y':'g'}">Долив ≈ ${usd(Math.floor(r.room*100)/100)} USDT</b>
  <span class="sub">≈ ${usd(r.room/r.leverage)} маржи при ${r.leverage}×</span>`
}
let allAccounts=null;
$('#portfolioAccount').onchange=()=>{if(allAccounts)render(allAccounts)};
function render(d){
  allAccounts=d;
  const sel=$('#portfolioAccount'),selected=sel.value,keys=Object.keys(d.accounts||{});
  sel.hidden=!d.multi;
  const options='<option value="">Все счета</option>'+keys.map(k=>'<option value="'+k+'">Счёт №'+k+'</option>').join('');
  if(sel.innerHTML!==options){sel.innerHTML=options;sel.value=keys.includes(selected)?selected:''}
  if(sel.value&&d.accounts?.[sel.value])d={...d.accounts[sel.value],partial:d.partial};
  LASTD=d;
  $('#roomNote').className=d.partial?'y':'m';
  $('#roomNote').textContent=(d.partial?'Неполная сводка · ':'')+(d.notes||[]).join(' | ');
  fillPosition(d.rows);
  const t=d.totals,a=d.account||{};
  renderCross(d.cross);
  $('#pulseRisk').innerHTML=gaugeStrip(d);
  const card=(k,v,c='')=>`<div class="card"><div class="k">${k}</div><div class="v ${c}">${v}</div></div>`;
  $('#cards').innerHTML=card('Позиций',d.rows.length)+(d.totalEquity!=null?card('Капитал, USDT',usd(d.totalEquity)):'')+card('Нереализ. PnL, USDT',usd(t.upnl,1),cl(t.upnl))
   +card('Маржа в позициях',usd(d.meters?.locked??t.margin)) +card('Свободно, USDT',usd(d.freeMargin??d.meters?.free));
  $('#extraCards').innerHTML=card('Объём позиций',usd(t.notional))+card('Риск до стопов',usd(t.risk,1),t.risk<0?'r':'m')
   +card('Цель по тейкам',usd(t.reward,1),t.reward>0?'g':'m')+card('Без стопа',t.no_sl,t.no_sl?'y':'g')
   +(t.fund_next!=null?card('Фандинг: след. выплата',`${usd(t.fund_next,1)} <span class="sub" style="display:inline">${fundTimer(Math.min(...d.rows.map(r=>r.fund_next||Infinity)))}</span>`,cl(t.fund_next)):'')
   +(t.fund_day!=null?card('Фандинг в сутки (по тек. ставкам)',usd(t.fund_day,1),cl(t.fund_day)):'')
   +(t.fund_paid!=null?card(t.fund_paid<0?'Фандинг: уплачено всего по позициям':'Фандинг: получено всего по позициям',usd(t.fund_paid,1),cl(t.fund_paid)):'')
;
  if(!d.rows.length){$('#tb').innerHTML='<tr><td colspan="7" class="empty">Открытых позиций нет</td></tr>';return}
  const groups=[];const gi={};
  for(const r of d.rows){if(!(r.symbol in gi)){gi[r.symbol]=groups.length;groups.push([])}groups[gi[r.symbol]].push(r)}
  $('#tb').innerHTML=groups.map(g=>g.length===1?rowHtml(g[0],'solo'):groupHead(g)+g.map((r,i)=>rowHtml(r,'gc'+(i===g.length-1?' last':''),i+1,gcol(r.symbol))).join('')+'<tr class="spacer"><td colspan="7"></td></tr>').join('')}
// цвет группы закреплён за монетой (хеш имени), палитра хорошо различима на тёмном фоне
const GCOL=['#4c9aff','#f5b041','#b47cff','#2ec4b6','#ff7aa8','#9ccc65','#ff8a50','#5ad1ff'];
// цвета выдаются по очереди: соседние группы всегда разные, монета держит свой цвет, пока открыта вкладка
const GMAP={};let gnext=0;
const gcol=sym=>GMAP[sym]||(GMAP[sym]=GCOL[(gnext++)%GCOL.length]);
function groupHead(g){
  const sum=k=>g.reduce((a,r)=>a+(r[k]||0),0);
  const sides=[...new Set(g.map(r=>r.side))];
  const net=g.reduce((a,r)=>a+r.qty*(r.side==='LONG'?1:-1),0);
  const avg=sd=>{const rs=g.filter(r=>r.side===sd);const q=rs.reduce((a,r)=>a+r.qty,0);return q?rs.reduce((a,r)=>a+r.entry*r.qty,0)/q:null};
  const upnl=sum('upnl'),margin=sum('margin'),risks=g.filter(r=>r.risk!=null),rews=g.filter(r=>r.reward!=null);
  const risk=risks.reduce((a,r)=>a+r.risk,0),rew=rews.reduce((a,r)=>a+r.reward,0);
  const liqs=g.filter(r=>r.liq_dist!=null),near=liqs.length?liqs.reduce((a,r)=>r.liq_dist<a.liq_dist?r:a):null;
  const sideTag=sides.length===1?`<span class="tag ${sides[0]==='LONG'?'L':'S'}">${sides[0]}</span>`:`<span class="tag ${net>=0?'L':'S'}">ХЕДЖ · нетто ${net>=0?'LONG':'SHORT'}</span>`;
  const entries=sides.map(sd=>`<span class="sub">${sides.length>1?(sd==='LONG'?'L ':'S '):'ср. '}${px(avg(sd))}</span>`).join('');
  return `<tr class="gh" style="--gc:${gcol(g[0].symbol)}"><td><b>${esc(g[0].symbol)}</b> · ${g.length} поз. ${sideTag}</td>
  <td>${usd(sum('notional'))}</td><td>${entries}</td><td class="${cl(upnl)}"><b>${usd(upnl,1)}</b></td>
  <td>${fundMini(g)}</td><td>${near?pc(near.liq_dist)+'<span class="sub">ближ. №'+(near.acct||1)+'</span>':'—'}</td><td>${pumpLink(g[0].symbol)}</td></tr>`}
function pumpLink(symbol){
  return `<a class="pumpJump" href="https://terminal.lookup.markets/app#chart?symbol=${encodeURIComponent(symbol)}" target="_blank" rel="noopener noreferrer" aria-label="Анализ ${esc(symbol)} в новой вкладке">Анализ ↗</a>`
}
const posDialog=$('#positionDetails');
let detailKey=null;
const posKey=r=>r.rowKey||JSON.stringify([r.acct,r.symbol,r.side,r.ctime,r.entry]);
function fillPosition(rows){
  if(!detailKey)return;
  const r=rows.find(x=>posKey(x)===detailKey);
  if(!r){posDialog.close();detailKey=null;return}
  const pair=(k,v)=>`<div><dt>${k}</dt><dd>${v}</dd></div>`;
  $('#detailTitle').textContent=r.symbol+' · Счёт №'+(r.acct||1);
  $('#detailData').innerHTML=`<div class="detailRoom">${roomText(r)}</div>
  <small>Запас до ликвидации по кроссу общий для монеты на счёте. Его нельзя складывать по строкам. Ход в PnL показан в сторону позиции. Шкала нелинейная, чтобы различать малые движения. Лимит общий для всех позиций этой монеты на одном счёте. Остатки строк не складываются. Доступная маржа и личные ограничения биржи могут уменьшить сумму.</small>
  <dl>${pair('Сторона',esc(r.side)+' · '+r.leverage+'× · '+(r.marginMode==='CROSS'?'кросс':'изолир.'))}
  ${pair('Вход',px(r.entry))}${pair('Количество',px(r.qty))}${pair('Маржа',usd(r.margin)+' USDT')}
  ${pair('Стопы',r.sl_all?.map(v=>px(v)).join(' · ')||'—')}${pair('Тейки',r.tp_all?.map(v=>px(v)).join(' · ')||'—')}
  ${pair('Риск и цель',riskCell(r))}${pair('Ликвидация',r.liq?px(r.liq)+' · '+pc(r.liq_dist):'—')}
  ${pair('Фандинг',fundCell(r))}${pair('Комиссии',usd(r.fee,1))}${pair('Открыта',ago(r.ctime))}</dl>`;
}
$('#tb').addEventListener('click',e=>{
  const tr=e.target.closest('tr[data-row]');
  if(!tr||e.target.closest('a,[data-ch]')||(!e.target.closest('button')&&window.getSelection()?.toString()))return;
  const r=LASTD?.rows[+tr.dataset.row];if(!r)return;
  detailKey=posKey(r);fillPosition(LASTD.rows);posDialog.showModal()
});
posDialog.addEventListener('close',()=>detailKey=null);
function rowHtml(r,cls,n,col){return `<tr data-row="${LASTD.rows.indexOf(r)}" class="${cls}"${col?` style="--gc:${col}"`:''}>
<td><b>${esc(r.symbol.replace(/USDT$/,''))}</b> <span class="tag ${r.side==='LONG'?'L':'S'}">${esc(r.side)} ${r.leverage||''}×</span> <span class="m">№${r.acct||1}</span> ${r.sl?'<span class="g">SL</span>':'<small class="y">без SL</small>'}${profitTrack(r)}</td>
<td>${usd(r.notional)}</td><td>${px(r.entry)}</td>
<td class="${cl(r.upnl)}"><b>${usd(r.upnl,1)}</b><span class="step">${r.validMark===false?'—':pc(r.move_pct,1)}</span></td>
<td>${fundMini([r])}</td>
<td>${r.liq?`<b class="${lc(r.liq_dist)}">${pc(r.liq_dist)}</b><span class="sub" title="Запас по монете в USDT, общий для кросса этого счёта">${finite(r.liq_buffer)?"≈ "+usd(r.liq_buffer):"—"}</span>${r.sl_before_liq===false?'<span class="sub r">Стоп за ликвидацией</span>':''}`:'—'}</td>
<td><button class="cbtn" type="button" aria-haspopup="dialog">Детали</button><button class="cbtn" data-ch="${esc(r.symbol)}">График</button>${pumpLink(r.symbol)}</td></tr>`}
function status(c,t){$('#st').innerHTML=`<span class="dot ${c}"></span>${t}`}
let fetchingPortfolio=false;
async function tick(){if(fetchingPortfolio)return;fetchingPortfolio=true;
  try{const d=await (await fetch('api/snapshot')).json();
    if(d.needLogin){location.reload();return}
    if(d.needKeys&&d.public){$('#err').style.display='block';$('#err').textContent='Ключи Bitunix не заданы на сервере (/etc/bitunix-terminal.env).';status('err','нет ключей');return}
    if(d.public)$('#lo').style.display='none';
    if(d.needKeys){$('#km').classList.add('show');status('','нет ключей');return}
    if(!d.ok){posDialog.close();$('#pulseRisk').innerHTML='';$('#extraCards').innerHTML='';$('#tb').innerHTML="";$('#cards').innerHTML="";$('#roomNote').textContent="Нет актуальных данных";renderCross(null);allAccounts=LASTD=null;$('#err').style.display='block';$('#err').textContent=d.error;status('err','ошибка');return}
    $('#err').style.display='none';render(d);status('on',(d.demo?'ДЕМО · ':'')+new Date(d.ts).toLocaleTimeString());
  }catch(e){posDialog.close();LASTD=allAccounts=null;$('#pulseRisk').innerHTML=$('#cards').innerHTML='';$('#roomNote').textContent='Нет связи · остатки устарели';status('err','терминал недоступен')}finally{fetchingPortfolio=false}}
function loop(){clearInterval(timer);tick();timer=setInterval(tick,+$('#iv').value)}
$('#iv').onchange=loop;
$('#kf').onsubmit=async e=>{e.preventDefault();await fetch('api/keys',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({api:$('#ka').value,secret:$('#ks').value})});$('#ks').value='';$('#km').classList.remove('show');loop()};
$('#lo').onclick=async()=>{await fetch('api/logout',{method:'POST'});$('#km').classList.add('show')};
/* ================= окно графика монеты ================= */
let LASTD=null;
const CTF={'15m':{lim:192,ms:9e5,bb:'15',bbp:'15min',name:'15м · 2 дня'},'1h':{lim:240,ms:36e5,bb:'60',bbp:'1h',name:'1ч · 10 дней'},'4h':{lim:180,ms:1.44e7,bb:'240',bbp:'4h',name:'4ч · 30 дней'}};
const CH={sym:null,tf:'1h',lq:true,ob:true,src:null,k:[],oi:[],tk:[],timer:null,loading:false,hover:null};
try{const v=JSON.parse(localStorage.getItem('pos-ch')||'{}');if(CTF[v.tf])CH.tf=v.tf;if(typeof v.lq==='boolean')CH.lq=v.lq;if(typeof v.ob==='boolean')CH.ob=v.ob}catch(e){}
const chSave=()=>{try{localStorage.setItem('pos-ch',JSON.stringify({tf:CH.tf,lq:CH.lq,ob:CH.ob}))}catch(e){}};
const CHOB=new Map();            // монета → снимки стакана, копятся пока открыто окно
const CNB=160;
const usdk=x=>{if(x==null||!isFinite(x))return'—';const a=Math.abs(x);return '$'+(a>=1e9?(x/1e9).toFixed(2)+'B':a>=1e6?(x/1e6).toFixed(2)+'M':a>=1e3?(x/1e3).toFixed(0)+'K':x.toFixed(0))};
async function gj(u){const r=await fetch(u);if(!r.ok)throw new Error('http '+r.status);return r.json()}
function chOpen(sym){
  CH.sym=sym;CH.k=[];CH.oi=[];CH.tk=[];CH.fr=[];CH.src=null;$('#chm').classList.add('on');document.body.style.overflow='hidden';
  $('#chT').textContent=sym.replace(/USDT$/,'')+' / USDT';$('#chSrc').textContent='загрузка…';$('#chSum').innerHTML='';chBtns();chLoad();
  clearInterval(CH.timer);CH.timer=setInterval(()=>{chDepth()},10000);
}
function chClose(){$('#chm').classList.remove('on');document.body.style.overflow='';CH.sym=null;clearInterval(CH.timer)}
function chBtns(){for(const b of document.querySelectorAll('#chTf [data-tf]'))b.setAttribute('aria-pressed',b.dataset.tf===CH.tf);
  $('#chLq').setAttribute('aria-pressed',CH.lq);$('#chOb').setAttribute('aria-pressed',CH.ob)}
async function chLoad(){
  const sym=CH.sym,tf=CH.tf,T=CTF[tf];if(!sym)return;CH.loading=true;
  let ok=false;
  try{
    const k=await gj(`api/bn/fapi/v1/klines?symbol=${sym}&interval=${tf}&limit=${T.lim}`);
    if(!Array.isArray(k)||!k.length)throw new Error('empty');
    const q=`?symbol=${sym}&period=${tf}&limit=${Math.min(T.lim,500)}`;
    const [oi,tk]=await Promise.all([gj('api/bn/futures/data/openInterestHist'+q).catch(()=>[]),gj('api/bn/futures/data/takerlongshortRatio'+q).catch(()=>[])]);
    if(CH.sym!==sym||CH.tf!==tf)return;
    CH.src='Binance';CH.k=k.map(r=>({t:+r[0],o:+r[1],h:+r[2],l:+r[3],c:+r[4]}));
    CH.oi=(Array.isArray(oi)?oi:[]).map(r=>[+r.timestamp,+r.sumOpenInterestValue]);CH.tk=(Array.isArray(tk)?tk:[]).map(r=>[+r.timestamp,+r.buySellRatio]);ok=true;
    const fr=await gj(`api/bn/fapi/v1/fundingRate?symbol=${sym}&startTime=${CH.k[0].t}&limit=1000`).catch(()=>[]);
    CH.fr=(Array.isArray(fr)?fr:[]).map(r=>[+r.fundingTime,+r.fundingRate]).sort((a,b)=>a[0]-b[0]);
  }catch(e){}
  if(!ok){try{
    const kk=await gj(`api/bb/v5/market/kline?category=linear&symbol=${sym}&interval=${T.bb}&limit=${T.lim}`);
    const L=(kk.result&&kk.result.list)||[];if(!L.length)throw new Error('empty');
    const [oi,ar]=await Promise.all([gj(`api/bb/v5/market/open-interest?category=linear&symbol=${sym}&intervalTime=${T.bbp}&limit=200`).catch(()=>null),
      gj(`api/bb/v5/market/account-ratio?category=linear&symbol=${sym}&period=${T.bbp}&limit=500`).catch(()=>null)]);
    if(CH.sym!==sym||CH.tf!==tf)return;
    CH.src='Bybit';CH.k=L.map(r=>({t:+r[0],o:+r[1],h:+r[2],l:+r[3],c:+r[4]})).sort((a,b)=>a.t-b.t);
    const cAt=t=>{let c=CH.k[0].c;for(const x of CH.k){if(x.t<=t)c=x.c;else break}return c};
    CH.oi=((oi&&oi.result&&oi.result.list)||[]).map(r=>[+r.timestamp,+r.openInterest*cAt(+r.timestamp)]).sort((a,b)=>a[0]-b[0]);
    CH.tk=((ar&&ar.result&&ar.result.list)||[]).map(r=>{const b=+r.buyRatio;return [+r.timestamp,b/Math.max(1e-6,1-b)]}).sort((a,b)=>a[0]-b[0]);ok=true;
    const fh=await gj(`api/bb/v5/market/funding/history?category=linear&symbol=${sym}&startTime=${CH.k[0].t}&endTime=${Date.now()}&limit=200`).catch(()=>null);
    CH.fr=((fh&&fh.result&&fh.result.list)||[]).map(r=>[+r.fundingRateTimestamp,+r.fundingRate]).sort((a,b)=>a[0]-b[0]);
  }catch(e){}}
  CH.loading=false;
  if(!ok){CH.src=null;$('#chSrc').textContent='нет данных';$('#chSum').innerHTML='<li class="m">Монеты нет ни на Binance, ни на Bybit — график и тепловые карты недоступны.</li>';chDraw();return}
  $('#chSrc').textContent='данные: '+CH.src+' · '+CTF[tf].name;
  chDepth();chDraw();
}
async function chDepth(){
  const sym=CH.sym;if(!sym||!CH.ob||!CH.src)return;
  try{let b,a;
    if(CH.src==='Binance'){const d=await gj(`api/bn/fapi/v1/depth?symbol=${sym}&limit=1000`);b=d.bids;a=d.asks}
    else{const d=await gj(`api/bb/v5/market/orderbook?category=linear&symbol=${sym}&limit=500`);b=d.result.b;a=d.result.a}
    const arr=CHOB.get(sym)||[];arr.push({t:Date.now(),b:b.map(x=>[+x[0],+x[1]]),a:a.map(x=>[+x[0],+x[1]])});if(arr.length>400)arr.shift();CHOB.set(sym,arr);
    if(CH.sym===sym)chDraw();
  }catch(e){}
}
// модель ликвидаций: прирост OI × типичные плечи → уровни; уровень гаснет, когда цена через него проходит
function chLiq(A,lo,hi){
  const n=A.length,G=new Float32Array(n*CNB),Lb=new Float64Array(CNB),Sb=new Float64Array(CNB),bin=p=>Math.floor((p-lo)/(hi-lo)*CNB);
  const LEV=[[10,.3],[20,.25],[50,.25],[100,.2]];
  for(let i=0;i<n;i++){const a=A[i],p=A[i-1];
    if(p&&a.oi&&p.oi&&a.oi>p.oi){const d=a.oi-p.oi,ls=a.tk?a.tk/(1+a.tk):0.5;
      for(const [L,w] of LEV){const bl=bin(a.c*(1-1/L+0.004)),bs=bin(a.c*(1+1/L-0.004));if(bl>=0&&bl<CNB)Lb[bl]+=d*ls*w;if(bs>=0&&bs<CNB)Sb[bs]+=d*(1-ls)*w}}
    const bl=bin(a.l),bh=bin(a.h);
    for(let b=Math.max(0,bl);b<CNB;b++)Lb[b]=0;
    for(let b=Math.min(CNB-1,bh);b>=0;b--)Sb[b]=0;
    for(let b=0;b<CNB;b++)G[i*CNB+b]=Lb[b]+Sb[b];
  }
  return {G,Lb,Sb};
}
function chBook(sn,lo,hi){const B=new Float64Array(CNB),A2=new Float64Array(CNB),bin=p=>Math.floor((p-lo)/(hi-lo)*CNB);
  for(const [p,q] of sn.b){const b=bin(p);if(b>=0&&b<CNB)B[b]+=p*q}for(const [p,q] of sn.a){const b=bin(p);if(b>=0&&b<CNB)A2[b]+=p*q}return [B,A2]}
const CPAL=[[0,[80,40,170]],[0.45,[230,60,140]],[0.75,[255,140,40]],[1,[255,240,90]]];
function cpal(v){for(let k=1;k<CPAL.length;k++)if(v<=CPAL[k][0]){const [a0,c0]=CPAL[k-1],[a1,c1]=CPAL[k],f=(v-a0)/(a1-a0);return c0.map((x,i)=>Math.round(x+(c1[i]-x)*f))}return CPAL[CPAL.length-1][1]}
function cimg(n,fill){const c=document.createElement('canvas');c.width=n;c.height=CNB;const g=c.getContext('2d'),im=g.createImageData(n,CNB);fill(im.data);g.putImageData(im,0,0);return c}
// мои уровни по монете из последнего снимка позиций
function chMine(sym){
  const rows=(LASTD&&LASTD.rows||[]).filter(r=>r.symbol===sym);if(!rows.length)return null;
  const side=rows[0].side,qty=rows.reduce((a,r)=>a+r.qty,0),avg=rows.reduce((a,r)=>a+r.qty*r.entry,0)/qty;
  const liqs=rows.map(r=>r.liq).filter(Boolean),sls=[...new Set(rows.flatMap(r=>r.sl_all||[]))],tps=[...new Set(rows.flatMap(r=>r.tp_all||[]))];
  return {rows,side,qty,avg,upnl:rows.reduce((a,r)=>a+r.upnl,0),liq:liqs.length?(side==='SHORT'?Math.min(...liqs):Math.max(...liqs)):null,sls,tps};
}
function chDraw(){
  const cv=$('#chC');if(!cv||!CH.sym)return;const W=cv.clientWidth,Ht=cv.clientHeight,R=devicePixelRatio||1;cv.width=W*R;cv.height=Ht*R;
  const g=cv.getContext('2d');g.scale(R,R);g.clearRect(0,0,W,Ht);if(!CH.k.length){g.fillStyle='#7c8799';g.font='13px ui-monospace,monospace';g.fillText(CH.loading||CH.src===undefined?'загрузка…':'нет данных',16,24);return}
  const T=CTF[CH.tf],bk=t=>Math.floor(t/T.ms)*T.ms;
  const OI=new Map(CH.oi.map(x=>[bk(x[0]),x[1]])),TK=new Map(CH.tk.map(x=>[bk(x[0]),x[1]]));let lo_=null;
  const A=CH.k.map(r=>{const v=OI.get(r.t);if(v!=null)lo_=v;return {...r,oi:lo_,tk:TK.get(r.t)??null}});
  const n=A.length,me=chMine(CH.sym),mark=(me&&me.rows[0].mark)||A[n-1].c;
  const FH=(CH.fr&&CH.fr.length)||(me&&me.rows[0].fund_rate!=null)?Math.round((Ht-30)*0.2):0;
  const padR=74,PW=Math.min(150,W*0.17),pw=W-padR,top=10,dates=20,ph=Ht-top-dates-FH-(FH?16:0),step=pw/n,bw=Math.max(1,step*0.62),X=i=>(i+0.5)*step;
  // диапазон: свечи ±6%, плюс мои уровни, если они не дальше чем на 60% от диапазона
  let lo=Math.min(...A.map(a=>a.l)),hi=Math.max(...A.map(a=>a.h));const span=hi-lo;
  const lv=[];if(me){for(const r of me.rows)lv.push(r.entry);lv.push(me.avg);for(const x of [...me.sls,...me.tps])lv.push(x);if(me.liq)lv.push(me.liq)}
  for(const v of lv){if(v>hi&&v<=hi+span*0.6)hi=v;if(v<lo&&v>=lo-span*0.6)lo=v}
  hi=Math.max(hi,mark*1.2);lo=Math.min(lo,mark*0.8);  // всегда видно ±20% от цены — зоны над и под ней
  const pd=(hi-lo)*0.06;lo=Math.max(0,lo-pd);hi+=pd;
  const Y=v=>top+(hi-v)/(hi-lo)*ph,binH=ph/CNB,yb=b=>top+ph-(b+1)*binH,mid=b=>lo+(b+0.5)*(hi-lo)/CNB;
  g.font='11px ui-monospace,Menlo,monospace';g.textBaseline='middle';
  // сетка и шкала
  g.strokeStyle='#1f2633';g.lineWidth=1;for(let j=1;j<8;j++){const v=lo+(hi-lo)*j/8,y=Y(v);g.beginPath();g.moveTo(0,y);g.lineTo(pw,y);g.stroke();g.fillStyle='#7c8799';g.textAlign='left';g.fillText(px(v),pw+6,y-6);g.fillText((v>=mark?'+':'')+((v/mark-1)*100).toFixed(0)+'%',pw+6,y+7)}
  // тепловая карта ликвидаций
  let LQ=null;if(CH.lq&&A.some(a=>a.oi)){LQ=chLiq(A,lo,hi);let mx=0;for(const v of LQ.G)if(v>mx)mx=v;
    if(mx>0){g.imageSmoothingEnabled=true;g.drawImage(cimg(n,d=>{for(let i=0;i<n;i++)for(let b=0;b<CNB;b++){const v=Math.sqrt(LQ.G[i*CNB+b]/mx);if(v<0.08)continue;const c=cpal(v),o=((CNB-1-b)*n+i)*4;d[o]=c[0];d[o+1]=c[1];d[o+2]=c[2];d[o+3]=Math.round(40+200*v)}}),0,0,n,CNB,0,top,pw,ph)}}
  // стакан: история снимков + текущие стены полосами
  let OBs=null;const arr=CH.ob?(CHOB.get(CH.sym)||[]):[];
  if(arr.length){const cols=new Map();for(const sn of arr){const ci=Math.min(n-1,Math.max(0,Math.floor((sn.t-A[0].t)/T.ms)));cols.set(ci,sn)}
    const bins=[...cols].map(([ci,sn])=>[ci,...chBook(sn,lo,hi)]);let mx=0;for(const [,B,A2] of bins)for(let b=0;b<CNB;b++)mx=Math.max(mx,B[b],A2[b]);
    if(mx>0){const last=bins[bins.length-1];OBs={B:last[1],A:last[2],mx};
      for(let b=0;b<CNB;b++){const v=Math.max(last[1][b],last[2][b])/mx;if(v<0.25)continue;g.fillStyle=last[1][b]>=last[2][b]?'#26c281':'#ef5350';g.globalAlpha=0.06+0.3*v;g.fillRect(0,yb(b),pw,Math.max(1,binH))}
      g.globalAlpha=1;g.drawImage(cimg(n,d=>{for(const [ci,B,A2] of bins)for(let b=0;b<CNB;b++){const vb=Math.sqrt(B[b]/mx),va=Math.sqrt(A2[b]/mx),v=Math.max(vb,va);if(v<0.12)continue;const o=((CNB-1-b)*n+ci)*4,c=vb>=va?[46,204,140]:[255,90,90];d[o]=c[0];d[o+1]=c[1];d[o+2]=c[2];d[o+3]=Math.round(60+190*v)}}),0,0,n,CNB,0,top,pw,ph)}}
  // свечи
  A.forEach((a,i)=>{const c=a.c>=a.o?'#26c281':'#ef5350';g.strokeStyle=c;g.fillStyle=c;const x=X(i);g.beginPath();g.moveTo(x,Y(a.h));g.lineTo(x,Y(a.l));g.stroke();const y0=Y(Math.max(a.o,a.c)),y1=Y(Math.min(a.o,a.c));g.fillRect(x-bw/2,y0,bw,Math.max(1,y1-y0))});
  // профили справа: ликвидации (широкие) и стакан (узкие)
  const PX=pw-PW;
  if(LQ){let m=0;for(let b=0;b<CNB;b++)m=Math.max(m,LQ.Lb[b],LQ.Sb[b]);if(m>0)for(let b=0;b<CNB;b++){const v=Math.max(LQ.Lb[b],LQ.Sb[b])/m;if(v<0.04)continue;g.fillStyle=LQ.Sb[b]>LQ.Lb[b]?'rgba(255,170,60,.75)':'rgba(180,120,255,.75)';const w=v*PW;g.fillRect(pw-w,yb(b),w,Math.max(1,binH-0.5))}}
  if(OBs){for(let b=0;b<CNB;b++){const vb=OBs.B[b]/OBs.mx,va=OBs.A[b]/OBs.mx,v=Math.max(vb,va);if(v<0.05)continue;g.fillStyle=vb>=va?'rgba(46,204,140,.85)':'rgba(255,90,90,.85)';const w=v*PW*0.6;g.fillRect(PX-w-6,yb(b),w,Math.max(1,binH-0.5))}}
  // мои уровни
  const hline=(v,col,txt,dash,wd)=>{if(v==null)return;const off=v>hi?'up':v<lo?'dn':null;g.setLineDash(dash||[]);g.strokeStyle=col;g.lineWidth=wd||1.2;g.fillStyle=col;g.textAlign='left';
    if(off){const y=off==='up'?top+8:top+ph-8;g.fillText((off==='up'?'↑ ':'↓ ')+txt+' '+px(v)+' ('+((v/mark-1)*100>0?'+':'')+((v/mark-1)*100).toFixed(0)+'%)',8,y);g.setLineDash([]);g.lineWidth=1;return}
    const y=Y(v);g.beginPath();g.moveTo(0,y);g.lineTo(pw,y);g.stroke();g.setLineDash([]);g.lineWidth=1;LBL.push({y,col,t:txt+' '+px(v)})};
  const LBL=[];
  if(me){const sc=me.side==='SHORT'?'#ff7aa8':'#5ad1ff';
    me.rows.forEach((r,i)=>hline(r.entry,sc,(me.rows.length>1?'вход #'+(i+1):'вход')+' '+(r.qty>=1000?(r.qty/1000).toFixed(1)+'K':r.qty),[4,4]));
    if(me.rows.length>1)hline(me.avg,'#ffffff','средняя',[],2);
    me.sls.forEach(v=>hline(v,'#ef5350','стоп',[8,4],1.5));me.tps.forEach(v=>hline(v,'#26c281','тейк',[8,4],1.5));
    if(me.liq)hline(me.liq,'#b47cff','ЛИКВИДАЦИЯ',[2,3],2)}
  // подписи уровней без наложения: раздвигаем по вертикали, к линии ведём выноску
  LBL.sort((p,q)=>p.y-q.y);let prev=-1e9;for(const l of LBL){l.ly=Math.max(l.y,prev+16);prev=l.ly}
  const over=LBL.length?LBL[LBL.length-1].ly-(top+ph-8):0;if(over>0)for(const l of LBL)l.ly-=over;
  for(const l of LBL){const tw=g.measureText(l.t).width+10;if(Math.abs(l.ly-l.y)>1){g.strokeStyle=l.col;g.beginPath();g.moveTo(6+tw,l.ly);g.lineTo(14+tw,l.y);g.stroke()}
    g.fillStyle='rgba(11,14,19,.85)';g.fillRect(6,l.ly-8,tw,16);g.fillStyle=l.col;g.textAlign='left';g.fillText(l.t,11,l.ly)}
  // текущая цена
  {const y=Y(mark);g.strokeStyle='#f5b041';g.setLineDash([1,3]);g.beginPath();g.moveTo(0,y);g.lineTo(pw,y);g.stroke();g.setLineDash([]);g.fillStyle='#f5b041';g.fillRect(pw,y-9,padR,18);g.fillStyle='#0b0e13';g.textAlign='left';g.fillText(px(mark),pw+5,y)}
  // панель фандинга: ставки по выплатам и накопленный платёж по моей позиции (оценка по истории ставок)
  if(FH){const f0=top+ph+16,f1=f0+FH,fm=(f0+f1)/2,t0=A[0].t,t1=A[n-1].t+T.ms,XT=t=>(t-t0)/(t1-t0)*pw;
    const FR=(CH.fr||[]).filter(x=>x[0]>=t0);const rNow=me?me.rows[0].fund_rate:null;const sg=me?(me.side==='LONG'?1:-1):0;
    const mxr=Math.max(0.0001,...FR.map(x=>Math.abs(x[1])),Math.abs(rNow||0));
    g.strokeStyle='#1f2633';g.strokeRect(0,f0,pw,FH);g.beginPath();g.moveTo(0,fm);g.lineTo(pw,fm);g.stroke();
    for(const [t,v] of FR){const x=XT(t),h=v/mxr*(FH/2-3);const against=me?(-sg*v<0):(v>0);g.fillStyle=against?'rgba(239,83,80,.85)':'rgba(38,194,129,.85)';g.fillRect(x-1.5,h>0?fm-h:fm,3,Math.max(1,Math.abs(h)))}
    if(rNow!=null){const h=rNow/mxr*(FH/2-3);g.fillStyle='#f5b041';g.fillRect(pw-5,h>0?fm-h:fm,5,Math.max(1,Math.abs(h)))}
    let cum=0,est=null;
    if(me&&FR.length){const pts=[];const c0=Math.min(...me.rows.map(r=>+r.ctime||Infinity));
      const pxAt=t=>{let c=A[0].c;for(const a of A){if(a.t<=t)c=a.c;else break}return c};
      for(const [t,v] of FR){if(t<c0)continue;const q=me.rows.filter(r=>(+r.ctime||0)<=t).reduce((a,r)=>a+r.qty,0);if(!q)continue;cum+=-sg*v*q*pxAt(t);pts.push([t,cum])}
      if(pts.length){est=cum;const m2=Math.max(1,...pts.map(p=>Math.abs(p[1])));g.strokeStyle='#f5b041';g.lineWidth=1.6;g.beginPath();pts.forEach((p,i)=>{const x=XT(p[0]),y=fm-p[1]/m2*(FH/2-3);i?g.lineTo(x,y):g.moveTo(x,y)});g.stroke();g.lineWidth=1;
        g.fillStyle='#f5b041';g.textAlign='left';g.fillText(usd(m2),pw+6,f0+7);g.fillText(usd(-m2),pw+6,f1-7)}}
    g.fillStyle='#7c8799';g.textAlign='right';g.fillText((mxr*100).toFixed(3)+'%',pw-8,f0+8);
    g.textAlign='left';g.fillStyle='#d7dde8';
    const paid=me?me.rows.reduce((a,r)=>a+(r.funding||0),0):null,nxt=me?me.rows.reduce((a,r)=>a+(r.fund_pay||0),0):null;
    g.fillText('Фандинг'+(rNow!=null?' · Bitunix сейчас '+(rNow*100).toFixed(4)+'%':'')+(me&&me.rows[0].fund_next?' · след. платёж '+usd(nxt,1)+' '+fundTimer(me.rows[0].fund_next):'')+(paid!=null?' · уплачено (Bitunix) '+usd(paid,1):'')+(est!=null?' · оценка по ставкам '+CH.src+' '+usd(est,1):''),4,f0-8);
    CH.fundEst=est}
  // даты
  g.fillStyle='#7c8799';g.textAlign='center';const nd=Math.max(1,Math.floor(n/7));for(let i=0;i<n;i+=nd){const d=new Date(A[i].t);g.fillText(String(d.getDate()).padStart(2,'0')+'.'+String(d.getMonth()+1).padStart(2,'0')+(CH.tf==='15m'?' '+String(d.getHours()).padStart(2,'0')+':00':''),X(i),Ht-8)}
  // перекрестие
  if(CH.hover){const {x,y}=CH.hover;g.strokeStyle='#7c8799';g.setLineDash([2,3]);g.beginPath();g.moveTo(0,y);g.lineTo(pw,y);g.moveTo(x,top);g.lineTo(x,top+ph);g.stroke();g.setLineDash([])}
  cv._m={A,lo,hi,top,ph,pw,step,n,LQ,OBs,mark,mid};
  chSummary(A,LQ,OBs,me,mark,mid);
}
function chSummary(A,LQ,OBs,me,mark,mid){
  const out=[];const f=(v,p)=>`<b>${esc(px(p))}</b> ${esc(usdk(v))} <span class="m">(${(p/mark-1)*100>0?'+':''}${((p/mark-1)*100).toFixed(1)}%)</span>`;
  const tops=(arr,cond)=>[...arr].map((v,b)=>[v,mid(b)]).filter(x=>x[0]>0&&cond(x[1])).sort((a,b)=>b[0]-a[0]).slice(0,3);
  if(me){const lots=me.rows.map((r,i)=>`#${i+1} ${esc(px(r.entry))} × ${esc(r.qty.toLocaleString('en-US'))} <span class="${r.upnl>=0?'g':'r'}">${r.upnl>=0?'+':''}${r.upnl.toFixed(0)}</span>`).join(' · ');
    out.push(`<b>Мои позиции</b> (${me.side}): ${lots} · средняя <b>${esc(px(me.avg))}</b> · итого <span class="${me.upnl>=0?'g':'r'}">${me.upnl>=0?'+':''}${me.upnl.toFixed(0)}</span>${me.liq?` · ликвидация <b style="color:#b47cff">${esc(px(me.liq))}</b> (${((me.liq/mark-1)*100>0?'+':'')+((me.liq/mark-1)*100).toFixed(1)}%)`:''}${me.sls.length?' · стоп '+me.sls.map(px).join(', '):''}${me.tps.length?' · тейк '+me.tps.map(px).join(', '):''}`)}
  if(me&&me.rows[0].fund_rate!=null){const r0=me.rows[0],pay=me.rows.reduce((a,r)=>a+(r.fund_pay||0),0),day=me.rows.reduce((a,r)=>a+(r.fund_day||0),0),paid=me.rows.reduce((a,r)=>a+(r.funding||0),0);
    out.push(`<b style="color:#f5b041">Фандинг</b>: ставка Bitunix <b class="${pay<0?'r':'g'}">${(r0.fund_rate*100).toFixed(4)}%</b> раз в ${r0.fund_int||'?'}ч · след. платёж <b class="${cl(pay)}">${usd(pay,1)}</b> ${fundTimer(r0.fund_next)} · в сутки <span class="${cl(day)}">${usd(day,1)}</span> · уже уплачено по позиции <span class="${cl(paid)}">${usd(paid,1)}</span>${CH.fundEst!=null?` · по истории ставок ${esc(CH.src)} ≈ ${usd(CH.fundEst,1)}`:''} <span class="m">(красные столбики — платишь, зелёные — получаешь, жёлтая линия — накопленный платёж)</span>`)}
  if(LQ){const sh=tops(LQ.Sb,p=>p>mark),lg=tops(LQ.Lb,p=>p<mark);const S=LQ.Sb.reduce((a,b)=>a+b,0),L=LQ.Lb.reduce((a,b)=>a+b,0);
    out.push(`<b style="color:#ffaa3c">Ликвидации шортов выше</b> (топливо роста): ${sh.map(x=>f(...x)).join(' · ')||'нет'} · всего ≈ ${esc(usdk(S))}`);
    out.push(`<b style="color:#b478ff">Ликвидации лонгов ниже</b> (топливо падения): ${lg.map(x=>f(...x)).join(' · ')||'нет'} · всего ≈ ${esc(usdk(L))}`)}
  else if(CH.lq)out.push('<span class="m">Нет истории открытого интереса — карта ликвидаций недоступна</span>');
  if(OBs){const as=tops(OBs.A,p=>p>mark),bs=tops(OBs.B,p=>p<mark);const n=(CHOB.get(CH.sym)||[]).length;
    out.push(`<b style="color:#ef5350">Стены продажи (сопротивление)</b>: ${as.map(x=>f(...x)).join(' · ')||'нет'}`);
    out.push(`<b style="color:#26c281">Стены покупки (поддержка)</b>: ${bs.map(x=>f(...x)).join(' · ')||'нет'} <span class="m">· снимков стакана: ${n}, копятся пока окно открыто</span>`)}
  else if(CH.ob)out.push('<span class="m">Стакан загружается…</span>');
  out.push('<span class="m">Карта ликвидаций — оценка по приросту открытого интереса и плечам 10–100x, не точные данные биржи. Стакан — '+esc(CH.src||'')+', ±диапазон графика.</span>');
  $('#chSum').innerHTML=out.map(x=>`<li>${x}</li>`).join('');
}
{
  const cv=$('#chC'),tip=$('#chTip');
  const mv=e=>{const m=cv._m;if(!m)return;const r=cv.getBoundingClientRect(),cx=(e.touches?e.touches[0].clientX:e.clientX)-r.left,cy=(e.touches?e.touches[0].clientY:e.clientY)-r.top;
    if(cx>m.pw||cy<m.top||cy>m.top+m.ph){tip.style.display='none';CH.hover=null;chDraw();return}
    CH.hover={x:cx,y:cy};chDraw();const p=m.hi-(cy-m.top)/m.ph*(m.hi-m.lo),b=Math.floor((p-m.lo)/(m.hi-m.lo)*CNB),i=Math.max(0,Math.min(m.n-1,Math.floor(cx/m.step))),a=m.A[i];
    const lq=m.LQ?(m.LQ.Sb[b]||0)+(m.LQ.Lb[b]||0):null,bb=m.OBs?m.OBs.B[b]||0:null,ba=m.OBs?m.OBs.A[b]||0:null,d=new Date(a.t);
    tip.innerHTML=`<b>${esc(px(p))}</b> <span class="m">${(p/m.mark-1)*100>0?'+':''}${((p/m.mark-1)*100).toFixed(1)}% от цены</span><br>${lq!=null?'ликвидации ≈ '+esc(usdk(lq))+'<br>':''}${bb!=null?'стакан: покупка '+esc(usdk(bb))+' · продажа '+esc(usdk(ba))+'<br>':''}<span class="m">${String(d.getDate()).padStart(2,'0')}.${String(d.getMonth()+1).padStart(2,'0')} ${String(d.getHours()).padStart(2,'0')}:${String(d.getMinutes()).padStart(2,'0')} · O ${esc(px(a.o))} H ${esc(px(a.h))} L ${esc(px(a.l))} C ${esc(px(a.c))}</span>`;
    tip.style.display='block';const tw=tip.offsetWidth;tip.style.left=Math.min(r.width-tw-6,cx+14)+'px';tip.style.top=Math.max(4,cy-10)+'px'};
  cv.addEventListener('mousemove',mv);cv.addEventListener('touchmove',mv,{passive:true});
  cv.addEventListener('mouseleave',()=>{tip.style.display='none';CH.hover=null;chDraw()});
  $('#chX').onclick=chClose;$('#chm').addEventListener('click',e=>{if(e.target.id==='chm')chClose()});
  document.addEventListener('keydown',e=>{if(e.key==='Escape'&&CH.sym)chClose()});
  $('#chTf').addEventListener('click',e=>{const b=e.target.closest('[data-tf]');if(!b)return;CH.tf=b.dataset.tf;chSave();chBtns();CH.k=[];chDraw();chLoad()});
  $('#chLq').onclick=()=>{CH.lq=!CH.lq;chSave();chBtns();chDraw()};
  $('#chOb').onclick=()=>{CH.ob=!CH.ob;chSave();chBtns();if(CH.ob)chDepth();chDraw()};
  new ResizeObserver(()=>{if(CH.sym)chDraw()}).observe(cv);
  $('#tb').addEventListener('click',e=>{const b=e.target.closest('[data-ch]');if(b){e.preventDefault();chOpen(b.dataset.ch)}});
  setInterval(()=>{if(CH.sym)chLoad()},60000);
}
loop();
</script></body></html>"""


BYBIT_PAGE = r"""<!DOCTYPE html><html lang="ru"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Bybit — подключение ключа</title>
<style>body{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;background:#0b0e13;color:#d7dde8;font:14px/1.5 ui-monospace,Menlo,Consolas,monospace}
form{background:#121722;border:1px solid #1f2633;border-radius:10px;padding:24px;width:440px;max-width:94vw}
h1{font-size:15px;margin:0 0 8px}p{color:#7c8799;font-size:12px;margin:0 0 14px}
input,button{width:100%;box-sizing:border-box;font:inherit;font-size:16px;padding:10px;border-radius:6px;border:1px solid #1f2633;background:#0b0e13;color:#d7dde8;margin-bottom:10px}
button{background:#f5b041;border-color:#f5b041;color:#0b0e13;font-weight:600;cursor:pointer}#m{min-height:1.5em}.ok{color:#26c281}.er{color:#ef5350}</style></head>
<body><form id="f"><h1>Bybit ▸ ключ для разбора</h1>
<p>Ключ только с правом <b>Read-Only</b>, привязанный к IP 185.207.67.49. Ключи хранятся в памяти сервера до перезапуска и уходят только в Bybit. Принимаются один раз.</p>
<input id="k" placeholder="API Key" autocomplete="off" required><input id="s" type="password" placeholder="API Secret" autocomplete="off" required>
<button id="b">Подключить</button><div id="m"></div></form>
<script>{const $=i=>document.getElementById(i);const B=location.pathname.replace(/bybit\/?$/,'');
fetch(B+'api/bybit/status').then(r=>r.json()).then(d=>{if(d.hasKeys){$('m').className='ok';$('m').textContent='Ключи Bybit уже подключены ✓';$('b').disabled=true}});
$('f').onsubmit=async e=>{e.preventDefault();$('m').className='';$('m').textContent='Проверяю ключ в Bybit…';
let r;try{const resp=await fetch(B+'api/bybit/keys',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({api:$('k').value,secret:$('s').value})});r=await resp.json().catch(()=>({ok:false,error:'Сервер не дождался ответа Bybit (HTTP '+resp.status+'). Напиши Claude.'}))}catch(err){r={ok:false,error:'Нет связи с сервером: '+err}}
$('s').value='';if(r.ok){$('m').className='ok';$('m').textContent='Подключено ✓ '+(r.readOnly==1?'Только чтение.':'ВНИМАНИЕ: у ключа есть права не только на чтение!')+' Можно закрыть страницу и написать Claude.';$('b').disabled=true}
else{$('m').className='er';$('m').textContent=r.error||'Ошибка'}}}</script></body></html>"""


LOGIN = r"""<!DOCTYPE html><html lang="ru"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Bitunix Terminal — вход</title>
<style>body{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;background:#0b0e13;color:#d7dde8;font:14px ui-monospace,Menlo,Consolas,monospace}
form{background:#121722;border:1px solid #1f2633;border-radius:10px;padding:24px;width:340px;max-width:92vw}
h1{font-size:14px;margin:0 0 14px;letter-spacing:.08em}input,button{width:100%;font:inherit;font-size:16px;padding:10px;border-radius:6px;border:1px solid #1f2633;background:#0b0e13;color:#d7dde8;margin-bottom:10px}
button{background:#4c9aff;border-color:#4c9aff;color:#fff;cursor:pointer}#e{color:#ef5350;min-height:1em}</style></head>
<body><form id="f"><h1>BITUNIX ▸ ВХОД</h1><input id="p" type="password" placeholder="Пароль терминала" autofocus required>
<button>Войти</button><div id="e"></div></form>
<script>document.getElementById('f').onsubmit=async e=>{e.preventDefault();
const r=await (await fetch('api/login',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({password:document.getElementById('p').value})})).json();
if(r.ok)location.reload();else document.getElementById('e').textContent='Неверный пароль'}</script></body></html>"""


def main():
    load_env()
    srv = ThreadingHTTPServer((HOST, PORT), Handler)
    url = f"http://{HOST}:{PORT}"
    print(f"Bitunix Terminal: {url}" + ("  [DEMO]" if DEMO else "") + ("  [пароль включён]" if PASSWORD else ""))
    print("Остановить: Ctrl+C")
    threading.Thread(target=equity_logger, daemon=True).start()
    if os.environ.get("SQZ_SCAN", "1") != "0":
        threading.Thread(target=charge_loop, daemon=True).start()
    if os.environ.get("SQZ_JOBS", "1") != "0" and not DEMO:
        threading.Thread(target=run_jobs, daemon=True).start()
    if "--no-browser" not in sys.argv and HOST in ("127.0.0.1", "localhost"):
        threading.Timer(0.8, lambda: webbrowser.open_new_tab(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
