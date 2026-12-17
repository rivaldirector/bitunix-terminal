"""Взвод перед сквизом: индикаторы, условия и сканер (общий код для бэктеста sqz_bt.py и терминала).

Данные Binance USDT-M, часовые: свечи, OI (в $), толпа (доля лонг-аккаунтов), киты (доля лонгов в позициях топ-трейдеров),
taker buy/sell, фандинг. Всё считается только по данным ДО момента расчёта.
Без внешних библиотек: только стандартный Python.
"""
import json, math, os, threading, time, urllib.parse, urllib.request

API = "https://fapi.binance.com"
_RL = threading.Lock()
_LAST = [0.0]
GAP = float(os.environ.get("SQZ_REQ_GAP", "0.34"))  # пауза между запросами ~3/с: лимит /futures/data — 1000 запросов за 5 минут


class Blocked(Exception):
    pass


def bn(path, **q):
    """GET к Binance с паузой между запросами и повторами. Blocked — если регион закрыт (451/403)."""
    url = API + path + ("?" + urllib.parse.urlencode(q) if q else "")
    for k in range(4):
        with _RL:
            w = _LAST[0] + GAP - time.time()
            if w > 0:
                time.sleep(w)
            _LAST[0] = time.time()
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "sqz"}), timeout=15) as r:
                return json.loads(r.read())
        except urllib.error.HTTPError as e:
            if e.code in (451, 403):
                raise Blocked(f"Binance закрыт с этого сервера (код {e.code})")
            if e.code in (418, 429):
                time.sleep(30 * (k + 1))
            elif e.code == 400:
                return None
        except Exception:
            time.sleep(2 + k * 2)
    return None


def universe(min_qv):
    ex = bn("/fapi/v1/exchangeInfo") or {}
    ok = {s["symbol"] for s in ex.get("symbols", []) if s.get("contractType") == "PERPETUAL"
          and s.get("status") == "TRADING" and s.get("quoteAsset") == "USDT"}
    tk = bn("/fapi/v1/ticker/24hr") or []
    return sorted(t["symbol"] for t in tk if t["symbol"] in ok and float(t["quoteVolume"]) >= min_qv)


# ---------------------------------------------------------------- загрузка
def _ratio(path, sym, start=None, limit=500):
    """Ряд /futures/data за период 1h: {час: значение}. Binance хранит только ~30 дней."""
    out, q = {}, dict(symbol=sym, period="1h", limit=limit)
    if start is None:
        rows = bn(path, **q) or []
        return rows
    allr, st = [], start
    while True:
        rows = bn(path, startTime=st, **q) or []
        if not rows:
            break
        allr += rows
        last = max(int(r["timestamp"]) for r in rows)
        if len(rows) < limit or last >= time.time() * 1000 - 3600e3:
            break
        st = last + 1
    return allr


def load(sym, hours, live=False):
    """Часовые ряды монеты за последние `hours` часов (+7 дней для 7-дневных признаков).
    live=True — облегчённо (только последние ~30 часов рядов /futures/data, 200 свечей) для сканера."""
    now = int(time.time() // 3600 * 3600)
    span = max(hours + 24 * 8, 210)
    kl = bn("/fapi/v1/klines", symbol=sym, interval="1h", limit=min(span, 1500)) or []
    if len(kl) < 200:
        return None
    k = [[int(r[0]) // 1000, float(r[1]), float(r[2]), float(r[3]), float(r[4]), float(r[7])] for r in kl if int(r[6]) // 1000 < now + 3600]
    if live:
        oi = bn("/futures/data/openInterestHist", symbol=sym, period="1h", limit=30) or []
        cr = bn("/futures/data/globalLongShortAccountRatio", symbol=sym, period="1h", limit=30) or []
        wh = bn("/futures/data/topLongShortPositionRatio", symbol=sym, period="1h", limit=30) or []
        tk = bn("/futures/data/takerlongshortRatio", symbol=sym, period="1h", limit=30) or []
        fr = bn("/fapi/v1/fundingRate", symbol=sym, limit=12) or []
    else:
        st = (now - min(hours, 29 * 24) * 3600) * 1000  # дальше 30 дней Binance не отдаёт
        oi = _ratio("/futures/data/openInterestHist", sym, st)
        cr = _ratio("/futures/data/globalLongShortAccountRatio", sym, st)
        wh = _ratio("/futures/data/topLongShortPositionRatio", sym, st)
        tk = _ratio("/futures/data/takerlongshortRatio", sym, st)
        fr = bn("/fapi/v1/fundingRate", symbol=sym, startTime=(now - span * 3600) * 1000, limit=1000) or []
    hr = lambda ts: int(ts) // 1000 // 3600 * 3600
    D = dict(sym=sym, k=k,
             oi={hr(r["timestamp"]): float(r["sumOpenInterestValue"]) for r in oi},
             crowd={hr(r["timestamp"]): float(r["longAccount"]) for r in cr},
             whale={hr(r["timestamp"]): float(r["longAccount"]) for r in wh},
             taker={hr(r["timestamp"]): float(r["buySellRatio"]) for r in tk},
             fund=sorted((int(r["fundingTime"]) // 1000, float(r["fundingRate"])) for r in fr))
    return D


# ---------------------------------------------------------------- признаки
def rsi_series(c, n=14):
    out = [None] * len(c)
    if len(c) <= n:
        return out
    g = l = 0.0
    for i in range(1, n + 1):
        d = c[i] - c[i - 1]; g += max(d, 0); l += max(-d, 0)
    g /= n; l /= n
    out[n] = 100 - 100 / (1 + g / l) if l else 100.0
    for i in range(n + 1, len(c)):
        d = c[i] - c[i - 1]; g = (g * (n - 1) + max(d, 0)) / n; l = (l * (n - 1) + max(-d, 0)) / n
        out[i] = 100 - 100 / (1 + g / l) if l else 100.0
    return out


def features(D, i, rsi=None, fund_now=None):
    """Признаки на ЗАКРЫТИЕ часа i (индекс в D['k']). None — если данных не хватает."""
    k = D["k"]
    if i < 168 or i >= len(k):
        return None
    t = k[i][0]  # начало часа; закрытие = t+3600; ряды /futures/data с меткой t+... берём последние <= t
    c = k[i][4]
    h = [x[2] for x in k[i - 167:i + 1]]; l = [x[3] for x in k[i - 167:i + 1]]

    def at(series, ts, back=0):
        for d in range(0, 4):  # допускаем пропуск до 3 часов
            v = series.get(ts - (back + d) * 3600)
            if v is not None:
                return v
        return None

    tt = t  # метка /futures/data — начало 1h-окна: значение за час, закончившийся в t+3600, имеет метку t
    oi, oi24, oi4, oi6 = at(D["oi"], tt), at(D["oi"], tt, 24), at(D["oi"], tt, 4), at(D["oi"], tt, 6)
    crowd6 = at(D["crowd"], tt, 6)
    crowd, whale = at(D["crowd"], tt), at(D["whale"], tt)
    crowd24, whale24 = at(D["crowd"], tt, 24), at(D["whale"], tt, 24)
    k4 = k[i - 3:i + 1]
    rng4 = sum(x[2] - x[3] for x in k4)
    wick = sum(x[2] - max(x[1], x[4]) for x in k4) / rng4 if rng4 else 0  # доля верхних теней за 4ч
    tk = [D["taker"].get(tt - j * 3600) for j in range(24)]; tk = [x for x in tk if x is not None]
    if fund_now is not None:
        fund = fund_now
    else:
        fund = None
        for ft, fv in reversed(D["fund"]):
            if ft <= t + 3600:
                fund = fv; break
    hi7, lo7 = max(h), min(l)
    p = max(range(168), key=lambda j: h[j])          # пик за 7 дней (индекс в окне)
    base = min(l[max(0, p - 72):p + 1])               # дно за 72ч до пика
    pump = h[p] / base - 1 if base else 0
    hold = (c - base) / (h[p] - base) if h[p] > base else 0
    r24 = max(h[-24:]) / min(l[-24:]) - 1
    v24 = [x[5] for x in k[i - 23:i + 1]]
    vol4 = (sum(v24[-4:]) / 4) / (sum(v24) / 24) if sum(v24) else None   # объём 4ч к среднему за сутки
    fr3 = sum(fv for ft, fv in D["fund"] if t + 3600 - 3 * 86400 < ft <= t + 3600) if D["fund"] else None
    f = dict(t=t, c=c,
             ch24=c / k[i - 24][4] - 1,
             ch4=c / k[i - 4][4] - 1,
             ch6=c / k[i - 6][4] - 1,
             oi6=(oi / oi6 - 1) if oi and oi6 else None,
             dcrowd6=(crowd - crowd6) if crowd is not None and crowd6 is not None else None,
             vol4=vol4, fr3=fr3,
             dcrowd=(crowd - crowd24) if crowd is not None and crowd24 is not None else None,
             dwhale=(whale - whale24) if whale is not None and whale24 is not None else None,
             wick=wick,
             oi24=(oi / oi24 - 1) if oi and oi24 else None,
             oi4=(oi / oi4 - 1) if oi and oi4 else None,
             oiusd=oi,
             crowd=crowd, whale=whale,
             gap=(whale - crowd) if whale is not None and crowd is not None else None,
             fund=fund,
             rsi=rsi[i] if rsi else rsi_series([x[4] for x in k[:i + 1]])[i],
             r24=r24, dd7=c / hi7 - 1, rng7=hi7 / lo7 - 1,
             pump=pump, hold=hold, peak_h=167 - p,
             taker=sum(tk) / len(tk) if tk else None)
    # лонг-сквиз без денег: цена за 6ч растёт, OI нет — шорты прогорают, а не новые лонги заходят
    if f["oi6"] is not None:
        f["div6"] = f["ch6"] - f["oi6"]
        f["burn"] = 1.0 if f["ch6"] >= 0.08 and f["oi6"] <= 0.02 else 0.0
    else:
        f["div6"] = None; f["burn"] = None
    # поглощение: после сильного роста цена встала на большом объёме и с верхними тенями
    f["absorb"] = 1.0 if f["ch24"] >= 0.20 and abs(f["ch4"]) <= 0.03 and (vol4 or 0) >= 1.2 and wick >= 0.3 else 0.0
    return f


# ---------------------------------------------------------------- обвал: эвристика терминала и модель вероятности
def cl01(x):
    return max(0.0, min(1.0, x))


def dn_heur(f):
    """«Пружина вниз» 0–100 — та же формула, что в карточке монеты терминала (по правилам, без обучения)."""
    sc = 0.0
    if f.get("crowd") is not None: sc += cl01((f["crowd"] - 0.5) / 0.25) * 25
    if f.get("gap") is not None: sc += cl01(-f["gap"] / 0.2) * 15
    fr3 = f.get("fr3")
    if fr3 is None and f.get("fund") is not None: fr3 = f["fund"] * 9
    if fr3 is not None: sc += cl01(fr3 / 0.003) * 20
    if f.get("oi24") is not None: sc += cl01(-f["oi24"] / 0.1) * cl01(f["ch24"] / 0.15) * 20
    sc += cl01(f["ch24"] / 0.4) * 10
    if f.get("rsi") is not None: sc += cl01((f["rsi"] - 70) / 15) * 10
    return round(sc)


DUMP_FEATS = ["ch24", "ch4", "ch6", "pump", "peak", "dd7", "rng7", "rsi", "fund", "fr3", "crowd", "dcrowd", "dcrowd6", "whale",
              "dwhale", "gap", "oi24", "oi4", "oi6", "div6", "burn", "taker", "wick", "r24", "vol4", "absorb", "ch24sq"]


def dump_x(f):
    """Вектор признаков для модели обвала (с обрезкой выбросов). None — пропуск (заменяется средним)."""
    g = lambda k: f.get(k)
    c = lambda v, a, b: None if v is None else max(a, min(b, v))
    return [c(g("ch24"), -0.5, 2), c(g("ch4"), -0.3, 0.6), c(g("ch6"), -0.3, 0.8), c(g("pump"), 0, 3),
            c(1 - (g("peak_h") or 0) / 168, 0, 1), c(g("dd7"), -0.8, 0), c(g("rng7"), 0, 4),
            None if g("rsi") is None else g("rsi") / 100, c(None if g("fund") is None else g("fund") * 1000, -2, 2),
            c(None if g("fr3") is None else g("fr3") * 100, -2, 2), g("crowd"), g("dcrowd"), g("dcrowd6"), g("whale"),
            g("dwhale"), g("gap"), c(g("oi24"), -0.5, 1.5), c(g("oi4"), -0.3, 0.6), c(g("oi6"), -0.3, 0.8),
            c(g("div6"), -0.5, 1), g("burn"), c(g("taker"), 0.5, 1.6), g("wick"), c(g("r24"), 0, 1.5), c(g("vol4"), 0, 5),
            g("absorb"), c((g("ch24") or 0) ** 2, 0, 4)]


def dump_prob(model, f):
    """Вероятность обвала по обученной логистической модели (dump_model.json); None — модели нет."""
    if not model or "w" not in model: return None
    x = dump_x(f); z = model["b"]
    for v, m, sd, w in zip(x, model["mu"], model["sd"], model["w"]):
        z += w * (((v if v is not None else m) - m) / sd)
    return 1 / (1 + math.exp(-max(-30, min(30, z))))


# ---------------------------------------------------------------- условия (семейство, ключ, подпись, проверка)
def _g(f, k):
    v = f.get(k)
    return v if v is not None else float("nan")

L, S_ = "L", "S"   # лонг-взвод (ждём рост) / шорт-взвод (ждём откат)
CONDS = [
    # ---- лонг: топливо для шорт-сквиза
    (L, "crowd", "crowd40", "толпа: лонгистов < 40%", lambda f: _g(f, "crowd") < 0.40),
    (L, "crowd", "crowd35", "толпа: лонгистов < 35%", lambda f: _g(f, "crowd") < 0.35),
    (L, "crowd", "crowd30", "толпа: лонгистов < 30%", lambda f: _g(f, "crowd") < 0.30),
    (L, "whale", "whale55", "киты: лонгов ≥ 55%", lambda f: _g(f, "whale") >= 0.55),
    (L, "whale", "whale60", "киты: лонгов ≥ 60%", lambda f: _g(f, "whale") >= 0.60),
    (L, "gap", "gap10", "киты лонговее толпы на ≥ 10 п.п.", lambda f: _g(f, "gap") >= 0.10),
    (L, "gap", "gap20", "киты лонговее толпы на ≥ 20 п.п.", lambda f: _g(f, "gap") >= 0.20),
    (L, "fund", "fund0", "фандинг < 0 (платят шортисты)", lambda f: _g(f, "fund") < 0),
    (L, "fund", "fund2", "фандинг ≤ −0.02%", lambda f: _g(f, "fund") <= -0.0002),
    (L, "oi24", "oi10", "OI за 24ч ≥ +10%", lambda f: _g(f, "oi24") >= 0.10),
    (L, "oi24", "oi25", "OI за 24ч ≥ +25%", lambda f: _g(f, "oi24") >= 0.25),
    (L, "oi4", "oi4", "OI за 4ч ≥ +5%", lambda f: _g(f, "oi4") >= 0.05),
    (L, "flat", "flat10", "боковик: размах 24ч ≤ 10%", lambda f: _g(f, "r24") <= 0.10),
    (L, "flat", "flat20", "боковик: размах 24ч ≤ 20%", lambda f: _g(f, "r24") <= 0.20),
    (L, "hold", "hold", "держит памп: был ≥ +50% за 7д, удержано ≥ 60%, пик ≥ 6ч назад",
     lambda f: f["pump"] >= 0.5 and f["hold"] >= 0.6 and f["peak_h"] >= 6),
    (L, "hold", "hold30", "держит памп: был ≥ +30% за 7д, удержано ≥ 60%, пик ≥ 6ч назад",
     lambda f: f["pump"] >= 0.3 and f["hold"] >= 0.6 and f["peak_h"] >= 6),
    (L, "dd", "dd15", "откат ≥ 15% от хая 7д", lambda f: f["dd7"] <= -0.15),
    (L, "vol", "rng50", "размах 7д ≥ 50% (живая монета)", lambda f: f["rng7"] >= 0.5),
    (L, "rsi", "rsi70", "RSI 1ч ≥ 70", lambda f: _g(f, "rsi") >= 70),
    (L, "rsi", "rsi35", "RSI 1ч ≤ 35", lambda f: _g(f, "rsi") <= 35),
    (L, "rsi", "rsimid", "RSI 1ч 45–65 (спокойно)", lambda f: 45 <= _g(f, "rsi") <= 65),
    (L, "taker", "taker", "taker buy/sell за 24ч ≥ 1.05", lambda f: _g(f, "taker") >= 1.05),
    # ---- шорт: перегрев, шорты уже прогорели, рост без новых денег
    (S_, "over", "over30", "перегрев: цена за 24ч ≥ +30%", lambda f: f["ch24"] >= 0.30),
    (S_, "over", "over50p", "перегрев: памп ≥ +50% за 7д, пик ≤ 12ч назад", lambda f: f["pump"] >= 0.5 and f["peak_h"] <= 12),
    (S_, "div", "div4", "рост на падающем OI: цена 4ч ≥ +3%, OI 4ч ≤ −2%", lambda f: f["ch4"] >= 0.03 and _g(f, "oi4") <= -0.02),
    (S_, "div", "div24", "рост на падающем OI: цена 24ч ≥ +10%, OI 24ч ≤ −5%", lambda f: f["ch24"] >= 0.10 and _g(f, "oi24") <= -0.05),
    (S_, "oiS", "oifall4", "OI за 4ч ≤ −5% (позиции закрываются)", lambda f: _g(f, "oi4") <= -0.05),
    (S_, "burn", "burn10", "шорты прогорели: доля лонгистов толпы +10 п.п. за 24ч", lambda f: _g(f, "dcrowd") >= 0.10),
    (S_, "burn", "burn5", "шорты прогорели: доля лонгистов толпы +5 п.п. за 24ч", lambda f: _g(f, "dcrowd") >= 0.05),
    (S_, "crowdS", "crowd60", "толпа: лонгистов ≥ 60%", lambda f: _g(f, "crowd") >= 0.60),
    (S_, "crowdS", "crowd70", "толпа: лонгистов ≥ 70%", lambda f: _g(f, "crowd") >= 0.70),
    (S_, "whaleS", "whaleout", "киты разгружают: доля лонгов −5 п.п. за 24ч", lambda f: _g(f, "dwhale") <= -0.05),
    (S_, "whaleS", "whale45", "киты: лонгов ≤ 45%", lambda f: _g(f, "whale") <= 0.45),
    (S_, "gapS", "gapneg", "толпа лонговее китов на ≥ 10 п.п.", lambda f: _g(f, "gap") <= -0.10),
    (S_, "fundS", "fundhot", "фандинг ≥ +0.03% (лонги переплачивают)", lambda f: _g(f, "fund") >= 0.0003),
    (S_, "fundS", "fundpos", "фандинг > +0.01%", lambda f: _g(f, "fund") > 0.0001),
    (S_, "rsiS", "rsi80", "RSI 1ч ≥ 80", lambda f: _g(f, "rsi") >= 80),
    (S_, "rsiS", "rsi70s", "RSI 1ч ≥ 70", lambda f: _g(f, "rsi") >= 70),
    (S_, "takerS", "takersell", "taker buy/sell за 24ч ≤ 0.95 (продают по рынку)", lambda f: _g(f, "taker") <= 0.95),
    (S_, "wick", "wick", "верхние тени: ≥ 40% размаха свечей за 4ч", lambda f: f["wick"] >= 0.40),
    (S_, "stall", "stall", "импульс встал: за 24ч ≥ +20%, за 4ч ≤ 0", lambda f: f["ch24"] >= 0.20 and f["ch4"] <= 0),
    (S_, "peak", "atpeak", "у хая 7д (не ниже −5%)", lambda f: f["dd7"] >= -0.05),
]
COND = {c[2]: c for c in CONDS}


def match(model, f):
    """Какие условия набора выполнены: [(ключ, подпись, да/нет)]."""
    out = []
    for k in (model or {}).get("conds", []):
        if k not in COND: continue
        try: ok = bool(COND[k][4](f))
        except Exception: ok = False
        out.append((k, COND[k][3], ok, COND[k][1]))
    return out


def sides(model):
    """sqz_model.json: {"long": {...}, "short": {...}}; старый формат (один набор) — это лонг."""
    if not model: return {}, {}
    if "conds" in model: return model, {}
    return model.get("long") or {}, model.get("short") or {}


# ---------------------------------------------------------------- живой сканер
def scan(model, min_qv=5e6, log=print, progress=None, pause=None, dump=None):
    """Проходит все монеты (оборот ≥ min_qv) и считает признаки сейчас. ~5 запросов на монету."""
    fund = {x["symbol"]: float(x["lastFundingRate"]) for x in (bn("/fapi/v1/premiumIndex") or [])}
    out = []
    U = universe(min_qv)
    for n, s in enumerate(U, 1):
        while pause and pause():
            time.sleep(20)
        if progress: progress(n, len(U))
        try:
            D = load(s, 0, live=True)
            if not D:
                continue
            i = len(D["k"]) - 1
            f = features(D, i, fund_now=fund.get(s))
            if not f:
                continue
            ml, ms = sides(model)
            mL, mS = match(ml, f), match(ms, f)
            pd = dump_prob(dump, f)
            out.append(dict(sym=s, f={k: v for k, v in f.items() if isinstance(v, (int, float)) or v is None},
                            mL=mL, hitL=sum(x[2] for x in mL), needL=len(mL),
                            mS=mS, hitS=sum(x[2] for x in mS), needS=len(mS),
                            pd=None if pd is None else round(pd, 3), heur=dn_heur(f)))
        except Blocked:
            raise
        except Exception as e:
            log(f"scan {s}: {e}")
    return out
