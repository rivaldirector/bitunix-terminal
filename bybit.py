"""Выгрузка данных Bybit (V5) для разбора ликвидаций. Только чтение.

Ключи: BYBIT_API_KEY / BYBIT_SECRET_KEY в /etc/bitunix-terminal.env.
Доступ к выгрузке — по одноразово выданному коду (pair), т.к. терминал может быть публичным.
"""
import hashlib
import hmac
import json
import os
import secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

BASE = os.environ.get("BYBIT_BASE", "https://api.bybit.com")
RECV = "10000"
DAY = 86_400_000
WEEK = 7 * DAY - 1
_state = {"token": None}
_lock = threading.Lock()


def keys():
    return os.environ.get("BYBIT_API_KEY", "").strip(), os.environ.get("BYBIT_SECRET_KEY", "").strip()


def has_keys():
    k, s = keys()
    return bool(k and s)


def pair():
    """Выдаёт код доступа один раз за запуск сервиса."""
    with _lock:
        if _state["token"]:
            return None
        _state["token"] = secrets.token_urlsafe(24)
        return _state["token"]


def check(token):
    t = _state["token"]
    return bool(t and token and hmac.compare_digest(str(token), t))


def ping():
    """Проверка связи сервера с Bybit без ключей: публичное время сервера."""
    out = {}
    for host in ("https://api.bybit.com", "https://api.bytick.com"):
        t0 = time.time()
        try:
            with urllib.request.urlopen(host + "/v5/market/time", timeout=6) as r:
                out[host] = {"ok": True, "status": r.status, "ms": int((time.time() - t0) * 1000),
                             "body": r.read(200).decode("utf-8", "ignore")}
        except urllib.error.HTTPError as e:
            out[host] = {"ok": False, "status": e.code, "ms": int((time.time() - t0) * 1000),
                         "body": e.read(300).decode("utf-8", "ignore")}
        except Exception as e:
            out[host] = {"ok": False, "error": str(e)[:200], "ms": int((time.time() - t0) * 1000)}
    return out


def call(path, params=None, signed=True, tries=4, timeout=15):
    params = {k: v for k, v in (params or {}).items() if v not in (None, "")}
    qs = urllib.parse.urlencode(params)
    headers = {"Content-Type": "application/json"}
    if signed:
        k, s = keys()
        ts = str(int(time.time() * 1000))
        sign = hmac.new(s.encode(), (ts + k + RECV + qs).encode(), hashlib.sha256).hexdigest()
        headers.update({"X-BAPI-API-KEY": k, "X-BAPI-TIMESTAMP": ts, "X-BAPI-RECV-WINDOW": RECV,
                        "X-BAPI-SIGN": sign, "X-BAPI-SIGN-TYPE": "2"})
    req = urllib.request.Request(BASE + path + ("?" + qs if qs else ""), headers=headers)
    for attempt in range(tries):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                data = json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            if e.code in (403, 429) and attempt < tries - 1:
                time.sleep(1.5 * (attempt + 1)); continue
            raise RuntimeError(f"Bybit HTTP {e.code} {path}: {e.read().decode('utf-8', 'ignore')[:300]}")
        if data.get("retCode") == 10006 and attempt < tries - 1:  # rate limit
            time.sleep(1.5 * (attempt + 1)); continue
        if data.get("retCode") != 0:
            raise RuntimeError(f"Bybit {path}: retCode={data.get('retCode')} {data.get('retMsg')}")
        return data.get("result") or {}
    raise RuntimeError(f"Bybit {path}: rate limit")


def paged(path, params, list_key="list", page_limit=100, max_pages=200):
    out, cursor = [], None
    for _ in range(max_pages):
        p = dict(params, limit=page_limit)
        if cursor:
            p["cursor"] = cursor
        res = call(path, p)
        out.extend(res.get(list_key) or [])
        cursor = res.get("nextPageCursor")
        if not cursor:
            break
        time.sleep(0.12)
    return out


def windows(start_ms, end_ms):
    t = start_ms
    while t < end_ms:
        yield t, min(t + WEEK, end_ms)
        t += WEEK + 1


def account_info():
    out = {}
    for name, path, params in [("info", "/v5/account/info", {}),
                               ("wallet", "/v5/account/wallet-balance", {"accountType": "UNIFIED"}),
                               ("api", "/v5/user/query-api", {})]:
        try:
            r = call(path, params)
            if name == "api":  # не отдаём сам ключ наружу
                r = {k: r.get(k) for k in ("readOnly", "permissions", "ips", "unified", "uta", "expiredAt")}
            out[name] = r
        except Exception as e:
            out[name] = {"error": str(e)}
    return out


def history(kind, start_ms, end_ms, symbol=None):
    """kind: txlog | exec | closed | orders. Окна по 7 дней, пагинация курсором."""
    rows, errors = [], []
    for a, b in windows(start_ms, end_ms):
        try:
            if kind == "txlog":
                try:
                    rows += paged("/v5/account/transaction-log",
                                  {"accountType": "UNIFIED", "category": "linear", "currency": "USDT",
                                   "startTime": a, "endTime": b}, page_limit=50)
                except RuntimeError as e:  # классический аккаунт
                    if "retCode" not in str(e):
                        raise
                    rows += paged("/v5/account/contract-transaction-log",
                                  {"currency": "USDT", "startTime": a, "endTime": b}, page_limit=50)
            elif kind == "exec":
                rows += paged("/v5/execution/list", {"category": "linear", "symbol": symbol,
                                                     "startTime": a, "endTime": b})
            elif kind == "closed":
                rows += paged("/v5/position/closed-pnl", {"category": "linear", "symbol": symbol,
                                                          "startTime": a, "endTime": b})
            elif kind == "orders":
                rows += paged("/v5/order/history", {"category": "linear", "symbol": symbol,
                                                    "startTime": a, "endTime": b}, page_limit=50)
            else:
                raise ValueError("kind")
        except Exception as e:
            errors.append(f"{a}-{b}: {e}")
        time.sleep(0.1)
    return {"ok": True, "kind": kind, "count": len(rows), "errors": errors[:20], "rows": rows}


def market(kind, symbol, start_ms, end_ms, interval="1"):
    """kind: mark | kline | funding | oi | risk. Публичные данные."""
    out = []
    if kind in ("mark", "kline"):
        path = "/v5/market/mark-price-kline" if kind == "mark" else "/v5/market/kline"
        step = {"1": 60_000, "3": 180_000, "5": 300_000, "15": 900_000, "60": 3_600_000}.get(str(interval), 60_000)
        t = start_ms
        while t < end_ms:
            e = min(t + step * 999, end_ms)
            res = call(path, {"category": "linear", "symbol": symbol, "interval": interval,
                              "start": t, "end": e, "limit": 1000}, signed=False)
            out += res.get("list") or []
            t = e + 1
            time.sleep(0.05)
        out = sorted({r[0]: r for r in out}.values(), key=lambda r: int(r[0]))
    elif kind == "funding":
        t = end_ms
        while t > start_ms:
            res = call("/v5/market/funding/history", {"category": "linear", "symbol": symbol,
                                                      "startTime": start_ms, "endTime": t, "limit": 200}, signed=False)
            lst = res.get("list") or []
            out += lst
            if len(lst) < 200:
                break
            t = int(lst[-1]["fundingRateTimestamp"]) - 1
    elif kind == "oi":
        cursor = None
        for _ in range(100):
            res = call("/v5/market/open-interest", {"category": "linear", "symbol": symbol, "intervalTime": "5min",
                                                    "startTime": start_ms, "endTime": end_ms, "limit": 200,
                                                    "cursor": cursor}, signed=False)
            out += res.get("list") or []
            cursor = res.get("nextPageCursor")
            if not cursor:
                break
    elif kind == "risk":
        out = (call("/v5/market/risk-limit", {"category": "linear", "symbol": symbol}, signed=False).get("list") or [])
    else:
        raise ValueError("kind")
    return {"ok": True, "kind": kind, "symbol": symbol, "count": len(out), "rows": out}
