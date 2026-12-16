"""11.12.2026 — 📸 pumpcard: карточки пампов в Telegram с размеченными уровнями (владелец: «бот, который будет присылать такие же сигналы
с размеченными уровнями» — по образцу канала с карточками «Обнаружен памп»).

Что делает: раз в 30 с берёт тикеры Bybit (linear, USDT, включая токенизированные акции/ETF — PUMP_TRADFI=0 выключает).
Памп = цена выросла на PUMP_PCT% (по умолч. 7) от минимума последних PUMP_WIN минут (60) и держится у хая окна (не ниже −3%),
оборот 24ч ≥ PUMP_MIN_TURN ($300k). По монете не чаще раза в PUMP_COOLDOWN часов (4), всего не больше PUMP_MAX карточек за 10 минут (6).
На памп рисует карточку: часовой график 16 дней, уровни (непробитые свинг-хаи над ценой и свинг-лои под ней, пробитые — до пробоя),
объём, MACD 12/26/9, RSI 1ч и 5м, плечо, оборот, ОИ, фандинг — и шлёт картинкой с подписью.

⚠️ Это информационная карточка, не вход. Проверка 11.2026 (START_HERE §5): «догонять начавшийся памп» — 24–29% в плюс, минус после
проскальзывания. Поэтому в карточке нет «▶️ Вход / ⏹ Выход», и она идёт в ОТДЕЛЬНЫЙ чат (PUMP_CHAT_ID), а не в чат сигналов.
Если PUMP_CHAT_ID не задан — только журнал (тихий режим).

Настройки — из окружения, файла PUMP_ENV_FILE или /opt/gridbot/.env: PUMP_CHAT_ID=… (обязательно для отправки), PUMP_BOT_TOKEN=… (если пусто — TELEGRAM_BOT_TOKEN),
  PUMP_BRAND=PUMP RADAR, PUMP_FOOTER=<a href="…">Bybit</a> (HTML-строка в конце подписи, напр. реф-ссылки), PUMP_PCT, PUMP_WIN,
  PUMP_MIN_TURN, PUMP_COOLDOWN, PUMP_MAX, PUMP_TRADFI, PUMP_FONT / PUMP_FONT_BOLD (пути к TTF с кириллицей).
Файлы (PUMP_HOME, по умолч. /root/.gridbot/pumpcard): {signals.jsonl, state.json, last.png}; стоп-кран /root/.gridbot/pumpcard/off
  --dry            один проход: найти пампы сейчас, нарисовать, напечатать подпись, без ТГ
  --card SYMBOL    нарисовать карточку по монете (напр. --card PEAQUSDT) в /root/.gridbot/pumpcard/card_SYMBOL.png, без ТГ
  --test SYMBOL    то же и сразу отправить в ТГ (проверка токена и чата)
"""
import json, os, re, sys, time
from collections import deque
from pathlib import Path
import requests
from PIL import Image, ImageDraw, ImageFont

B = "https://api.bybit.com/v5/market/"
STABLE = set("USDC USDE XAUT PAXG FDUSD DAI USD1 TUSD RLUSD PYUSD USDD USDP EURC BUIDL USTC".split())
DRY = "--dry" in sys.argv


def env():
    out = dict(os.environ)
    for path in (os.environ.get("PUMP_ENV_FILE"), "/opt/gridbot/.env"):
        try:
            for line in open(path):
                if "=" in line and not line.startswith("#"):
                    k, v = line.strip().split("=", 1); out.setdefault(k.strip(), v.strip().strip('"').strip("'"))
        except Exception: pass
    return out
E = env()
HOME = Path(E.get("PUMP_HOME") or "/root/.gridbot/pumpcard"); HOME.mkdir(parents=True, exist_ok=True)
SIGLOG, STATE, OFF = HOME / "signals.jsonl", HOME / "state.json", HOME / "off"
cfg = lambda k, d: type(d)(E.get(k) or d)
PCT, WIN, MIN_TURN = cfg("PUMP_PCT", 7.0), cfg("PUMP_WIN", 60), cfg("PUMP_MIN_TURN", 300000.0)
COOLDOWN, MAXN, TRADFI = cfg("PUMP_COOLDOWN", 4.0), cfg("PUMP_MAX", 6), E.get("PUMP_TRADFI", "1") != "0"
BRAND = E.get("PUMP_BRAND") or "PUMP RADAR"
SHOW_DAYS = max(2, min(16, int(float(E.get("PUMP_DAYS") or 5))))  # сколько дней показывать на графике карточки


def get(p, **q):
    for k in range(4):
        try:
            j = requests.get(B + p, params=q, timeout=12).json()
            if j.get("retCode") == 0: return j["result"]
        except Exception: pass
        time.sleep(1 + k)
    return None


# ------------------------------------------------------------------ данные
INSTR = [0, {}]
def instruments():
    """символ → (макс. плечо, тип). Раз в час."""
    if time.time() - INSTR[0] > 3600:
        r = get("instruments-info", category="linear", limit=1000)
        if r:
            INSTR[1] = {x["symbol"]: (float(x.get("leverageFilter", {}).get("maxLeverage") or 0), x.get("symbolType") or "")
                        for x in r["list"] if x.get("status") == "Trading"}
            INSTR[0] = time.time()
    return INSTR[1]

def tickers():
    r = get("tickers", category="linear"); out = {}
    if not r: return out
    ins = instruments()
    for x in r["list"]:
        s = x["symbol"]
        if not s.endswith("USDT") or s[:-4] in STABLE or s not in ins: continue
        if not TRADFI and ins[s][1] in ("stock", "ETF", "commodity", "forex"): continue
        try:
            out[s] = dict(px=float(x["lastPrice"]), p1h=float(x.get("prevPrice1h") or 0), turn=float(x["turnover24h"]),
                          oi=float(x.get("openInterestValue") or 0), fr=float(x.get("fundingRate") or 0), lev=ins[s][0])
        except Exception: pass
    return out

def klines(sym, interval, limit):
    r = get("kline", category="linear", symbol=sym, interval=interval, limit=limit)
    if not r: return []
    return sorted([[int(y[0]) // 1000, float(y[1]), float(y[2]), float(y[3]), float(y[4]), float(y[6])] for y in r["list"]])


# ------------------------------------------------------------------ индикаторы и уровни
def ema(v, n):
    k, out, e = 2 / (n + 1), [], None
    for x in v: e = x if e is None else x * k + e * (1 - k); out.append(e)
    return out

def macd(c):
    m = [a - b for a, b in zip(ema(c, 12), ema(c, 26))]; s = ema(m, 9)
    return m, s, [a - b for a, b in zip(m, s)]

def rsi(c, n=14):
    if len(c) <= n: return None
    g = l = 0.0
    for i in range(1, n + 1):
        d = c[i] - c[i - 1]; g += max(d, 0); l += max(-d, 0)
    g /= n; l /= n
    for i in range(n + 1, len(c)):
        d = c[i] - c[i - 1]; g = (g * (n - 1) + max(d, 0)) / n; l = (l * (n - 1) + max(-d, 0)) / n
    return 100.0 if l == 0 else 100 - 100 / (1 + g / l)

def levels(k, price, piv=8):
    """Свинг-хаи/лои (экстремум ±piv часов). Линия идёт от свинга до пробоя или до правого края.
    Выбор: 3 ближайших непробитых хая над ценой (сопротивление), 2 ближайших непробитых лоя под ценой (поддержка),
    уровни ближе 1.2% друг к другу склеиваются. Нет хаев выше — хай периода."""
    H = [x[2] for x in k]; L = [x[3] for x in k]; n = len(k); out = []
    for i in range(piv, n - 2):
        lo, hi = max(0, i - piv), min(n, i + piv + 1)
        if H[i] == max(H[lo:hi]):
            br = next((j for j in range(i + 1, n) if H[j] > H[i] * 1.002), None)
            out.append(dict(px=H[i], i0=i, i1=br if br is not None else n - 1, broken=br is not None, kind="R"))
        if L[i] == min(L[lo:hi]):
            br = next((j for j in range(i + 1, n) if L[j] < L[i] * 0.998), None)
            out.append(dict(px=L[i], i0=i, i1=br if br is not None else n - 1, broken=br is not None, kind="S"))
    def pick(c, nmax):
        res = []
        for x in c:
            if all(abs(x["px"] / y["px"] - 1) > 0.012 for y in res): res.append(x)
            if len(res) == nmax: break
        return res
    R = pick(sorted([x for x in out if x["kind"] == "R" and not x["broken"] and x["px"] > price * 1.003], key=lambda x: x["px"]), 3)
    S = pick(sorted([x for x in out if x["kind"] == "S" and not x["broken"] and x["px"] < price * 0.997], key=lambda x: -x["px"]), 2)
    if not R and n:
        i = max(range(n), key=lambda j: H[j])
        if H[i] > price * 1.003: R = [dict(px=H[i], i0=i, i1=n - 1, broken=False, kind="R")]
    # последний пробитый пампом хай (под ценой, не дальше 8%) — видно, что памп взял
    took = [x for x in out if x["kind"] == "R" and x["broken"] and x["i1"] >= n - 6 and price * 0.92 <= x["px"] < price]
    T = sorted(took, key=lambda x: -x["px"])[:1]
    for x in T: x["kind"] = "B"
    return R + S + T


# ------------------------------------------------------------------ рисование
def _font(bold, size):
    cand = [E.get("PUMP_FONT_BOLD" if bold else "PUMP_FONT"),
            "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf" if bold else "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
            "/usr/share/fonts/dejavu/DejaVuSans-Bold.ttf" if bold else "/usr/share/fonts/dejavu/DejaVuSans.ttf",
            "/System/Library/Fonts/Supplemental/Arial Bold.ttf" if bold else "/System/Library/Fonts/Supplemental/Arial.ttf"]
    for p in cand:
        if p and os.path.exists(p): return ImageFont.truetype(p, size)
    return ImageFont.load_default(size)

def fp(p):
    if not p: return "—"
    if p >= 1000: return f"{p:.1f}"
    if p >= 1: return f"{p:.4g}" if p < 100 else f"{p:.2f}"
    return f"{p:.4g}"

def fusd(x):
    a = abs(x)
    return "$" + (f"{x/1e9:.2f}B" if a >= 1e9 else f"{x/1e6:.1f}M" if a >= 1e6 else f"{x/1e3:.1f}K" if a >= 1e3 else f"{x:.0f}")

S = 2  # рисуем в 2 раза крупнее и уменьшаем — сглаженные линии без лишних библиотек
BG, PANEL, GOLD, GOLD2 = (10, 10, 11), (14, 14, 15), (201, 168, 92), (232, 205, 140)
TXT, MUT, GRID = (226, 226, 222), (125, 125, 120), (34, 34, 34)
UP, DN, UPV, DNV = (38, 186, 120), (214, 84, 84), (38, 120, 82), (130, 56, 56)

def card(sym, k, k5, info, lv, ref, path):
    """k — часовые свечи [t,o,h,l,c,turnover] (последние 384), k5 — 5м для RSI; info — тикер; ref — цена «от»."""
    W, H = 1200, 1330
    img = Image.new("RGB", (W * S, H * S), BG); d = ImageDraw.Draw(img)
    f = lambda b, s: _font(b, s * S)
    R = lambda box, **kw: d.rounded_rectangle([v * S for v in box], radius=kw.pop("r", 10) * S, **kw)
    T = lambda xy, t, fn, fill, **kw: d.text((xy[0] * S, xy[1] * S), t, font=fn, fill=fill, **kw)
    Ln = lambda pts, fill, w=1: d.line([(x * S, y * S) for x, y in pts], fill=fill, width=max(1, int(w * S)))
    px, c = info["px"], [x[4] for x in k]
    pct = (px / ref - 1) * 100
    r1, r5 = rsi(c), rsi([x[4] for x in k5]) if k5 else None
    base = sym[:-4]
    # показываем последние PUMP_DAYS дней (по умолч. 5): свечи шире, движения видны
    off = max(0, len(k) - SHOW_DAYS * 24)
    kk = k[off:]
    n = len(kk)
    chg = (px / kk[0][4] - 1) * 100 if kk else 0

    # шапка
    R((16, 14, W - 16, 96), fill=PANEL, outline=GOLD, width=S)
    T((34, 24), BRAND, f(False, 11), MUT)
    T((34, 44), f"{base}/USDT", f(True, 28), TXT)
    tw = d.textlength(f"{base}/USDT", font=f(True, 28)) / S
    bx = 34 + tw + 36
    badge = f"▲ +{pct:.2f}%"; bw = d.textlength(badge, font=f(True, 22)) / S + 28
    R((bx, 36, bx + bw, 78), fill=(16, 30, 22), outline=GOLD, width=S, r=6)
    T((bx + 14, 43), badge, f(True, 22), (90, 220, 150))
    T((bx + bw + 20, 46), f"{fp(ref)} → {fp(px)}", f(False, 20), TXT)
    Ln([(W - 300, 28), (W - 300, 84)], GOLD, 1)
    T((W - 282, 32), "RSI 1H", f(True, 15), GOLD2); T((W - 210, 32), f"{r1:.1f}" if r1 is not None else "—", f(True, 15), GOLD2)
    T((W - 282, 58), "RSI 5M", f(True, 15), GOLD2); T((W - 210, 58), f"{r5:.1f}" if r5 is not None else "—", f(True, 15), GOLD2)
    if info.get("lev"): T((W - 40, 52), f"x{info['lev']:g}", f(False, 16), TXT, anchor="ra")

    # панель графика
    R((16, 110, W - 16, H - 14), fill=PANEL, outline=GOLD, width=S)
    R((34, 124, 82, 150), fill=GOLD, r=6); T((58, 137), "1H", f(True, 15), BG, anchor="mm")
    T((96, 128), f"{SHOW_DAYS} дн: {'+' if chg >= 0 else ''}{chg:.1f}%", f(True, 15), (90, 220, 150) if chg >= 0 else (240, 110, 110))
    X0, X1 = 40, W - 190
    PY0, PY1, VY0, VY1, MY0, MY1 = 175, 935, 950, 1030, 1095, 1225
    step = (X1 - X0) / max(n, 1); bw2 = max(step * 0.66, 1.0)
    X = lambda i: X0 + (i + 0.5) * step
    # шкала — только по свечам окна (+6%); далёкие уровни не сплющивают график, а уходят в стрелки у края
    lo = min(x[3] for x in kk); hi = max(x[2] for x in kk)
    rng = hi - lo or hi * 0.01
    near = [x for x in lv if lo - rng * 0.25 <= x["px"] <= hi + rng * 0.25]
    far = [x for x in lv if x not in near]
    for x in near: lo = min(lo, x["px"]); hi = max(hi, x["px"])
    pad = (hi - lo) * 0.06 or hi * 0.01; lo -= pad; hi += pad
    Y = lambda p: PY1 - (p - lo) / (hi - lo) * (PY1 - PY0)
    rel = lambda p: f"{(p / px - 1) * 100:+.0f}%".replace("-", "−")
    # сетка и шкала цены: цена + % от текущей
    ticks = [lo + (hi - lo) * j / 6 for j in range(1, 6)]
    busy = [Y(x["px"]) for x in near] + [Y(px)]
    for p in ticks:
        Ln([(X0, Y(p)), (X1, Y(p))], GRID, 1)
        if all(abs(Y(p) - b) > 18 for b in busy):
            T((X1 + 14, Y(p) - 8), fp(p), f(False, 13), MUT); T((W - 34, Y(p) - 8), rel(p), f(False, 13), MUT, anchor="ra")
    # уровни (индексы — в полном ряду k, сдвигаем на окно)
    placed, yp0 = [], Y(px)
    for x in near:
        col = {"R": (200, 200, 196), "S": (90, 200, 140), "B": GOLD}[x["kind"]]
        y = Y(x["px"]); xa = X(max(0, x["i0"] - off)); xb = X1 if not x["broken"] else X(max(0, x["i1"] - off))
        Ln([(xa, y), (xb, y)], col, 1.6)
        if x["kind"] == "B":
            xx = xb
            while xx < X1: Ln([(xx, y), (min(xx + 6, X1), y)], col, 1.2); xx += 12
        ly = y
        for b in placed:
            if abs(ly - b) < 18: ly = b + 18 if ly >= b else b - 18
        placed.append(ly)
        if abs(ly - yp0) > 18:
            T((X1 + 14, ly - 8), fp(x["px"]), f(True, 13), col); T((W - 34, ly - 8), rel(x["px"]), f(True, 13), col, anchor="ra")
    for x in far:  # уровень за пределами графика — стрелка у края
        up_ = x["px"] > hi; col = {"R": (200, 200, 196), "S": (90, 200, 140), "B": GOLD}[x["kind"]]
        yy = PY0 + 6 if up_ else PY1 - 22
        T((X1 - 8, yy), f"{'↑' if up_ else '↓'} {fp(x['px'])} ({rel(x['px'])})", f(True, 13), col, anchor="ra")
    # свечи
    for i, (t, o, h, l, cl, v) in enumerate(kk):
        col = UP if cl >= o else DN; xc = X(i)
        Ln([(xc, Y(h)), (xc, Y(l))], col, 1.2)
        y0, y1 = sorted((Y(o), Y(cl))); y1 = max(y1, y0 + 1)
        d.rectangle([(xc - bw2 / 2) * S, y0 * S, (xc + bw2 / 2) * S, y1 * S], fill=col)
    # хай и лой окна с размахом в %
    ih = max(range(n), key=lambda i: kk[i][2]); il = min(range(n), key=lambda i: kk[i][3])
    H_, L_ = kk[ih][2], kk[il][3]
    T((X(ih), Y(H_) - 24), f"хай {fp(H_)}" + (f" · +{(H_ / L_ - 1) * 100:.0f}% от лоя" if il < ih else ""), f(True, 14), TXT, anchor="ma" if 0.15 < ih / n < 0.85 else ("la" if ih / n <= 0.15 else "ra"))
    T((X(il), Y(L_) + 8), f"лой {fp(L_)}" + (f" · −{(1 - L_ / H_) * 100:.0f}% от хая" if ih < il else ""), f(True, 14), TXT, anchor="ma" if 0.15 < il / n < 0.85 else ("la" if il / n <= 0.15 else "ra"))
    # текущая цена: пунктир, ценник
    yp = Y(px); xx = X0
    while xx < X1: Ln([(xx, yp), (min(xx + 3, X1), yp)], (150, 150, 140), 1); xx += 7
    R((X1 + 6, yp - 13, W - 26, yp + 13), fill=(46, 160, 100), r=4); T((X1 + 14, yp - 9), fp(px), f(True, 14), (8, 20, 12))
    # скобка пампа: от цены «от» до текущей
    yr = Y(ref); xb_ = X1 - 6
    Ln([(xb_, yr), (xb_, yp)], (90, 220, 150), 2.5); Ln([(xb_ - 6, yr), (xb_ + 2, yr)], (90, 220, 150), 2); Ln([(xb_ - 6, yp), (xb_ + 2, yp)], (90, 220, 150), 2)
    T((xb_ - 12, (yr + yp) / 2 - 10), f"ПАМП +{pct:.1f}%", f(True, 16), (90, 220, 150), anchor="ra")
    # объём
    vmax = max(x[5] for x in kk) or 1
    for i, x in enumerate(kk):
        hgt = x[5] / vmax * (VY1 - VY0); xc = X(i)
        d.rectangle([(xc - bw2 / 2) * S, (VY1 - hgt) * S, (xc + bw2 / 2) * S, VY1 * S], fill=UPV if x[4] >= x[1] else DNV)
    # даты
    import datetime as _dt
    for i in range(0, n, max(n // 6, 1)):
        T((max(X(i), X0 + 40), 1042), _dt.datetime.fromtimestamp(kk[i][0], _dt.timezone.utc).strftime("%d.%m %H:%M"), f(False, 12), MUT, anchor="ma")
    # MACD (считаем по всему ряду, показываем окно)
    T((X0, MY0 - 20), "MACD", f(False, 12), MUT)
    m, sg, hs = (a[off:] for a in macd(c))
    mm = max(max(abs(v) for v in m + sg + hs), 1e-12)
    YM = lambda v: (MY0 + MY1) / 2 - v / mm * (MY1 - MY0) / 2
    Ln([(X0, YM(0)), (X1, YM(0))], GRID, 1)
    for i, v in enumerate(hs):
        xc = X(i); y0, y1 = sorted((YM(0), YM(v)))
        d.rectangle([(xc - bw2 / 2) * S, y0 * S, (xc + bw2 / 2) * S, max(y1, y0 + 0.5) * S], fill=(56, 110, 70) if v >= 0 else (120, 64, 56))
    Ln([(X(i), YM(v)) for i, v in enumerate(m)], (236, 230, 210), 1.4)
    Ln([(X(i), YM(v)) for i, v in enumerate(sg)], GOLD, 1.4)
    # подвал
    Ln([(34, 1252), (W - 34, 1252)], GRID, 1)
    T((34, 1272), "РЫНОЧНЫЕ ПОКАЗАТЕЛИ", f(True, 13), MUT)
    T((34 + d.textlength("РЫНОЧНЫЕ ПОКАЗАТЕЛИ", font=f(True, 13)) / S + 14, 1272), metrics(info), f(False, 13), TXT)
    T((W - 34, 1272), f"часовые свечи · {SHOW_DAYS} дней · Bybit", f(False, 12), MUT, anchor="ra")
    img = img.resize((W, H), Image.LANCZOS)
    img.save(path, "PNG")
    return r1, r5

def metrics(info):
    return f"x{info.get('lev', 0):g} / оборот {fusd(info['turn'])} / ОИ {fusd(info['oi'])} / фандинг {info['fr'] * 100:.4f}%"


# ------------------------------------------------------------------ подпись и отправка
def caption(sym, info, ref, lv, r1, r5):
    px = info["px"]; pct = (px / ref - 1) * 100
    dist = lambda p: f"{(p / px - 1) * 100:+.1f}%".replace("-", "−")
    R = [x for x in lv if x["kind"] == "R"]; Sp = [x for x in lv if x["kind"] == "S"]; Bk = [x for x in lv if x["kind"] == "B"]
    L = [f"<b>{sym} ▲ +{pct:.2f}%</b>", "Обнаружен памп", "", "<b>Движение цены</b>", f"{fp(ref)} → {fp(px)}", "", "<b>Уровни</b>"]
    if R: L.append("Сопротивление: " + " · ".join(f"{fp(x['px'])} ({dist(x['px'])})" for x in R))
    if Bk: L.append("Пробит пампом: " + " · ".join(f"{fp(x['px'])} ({dist(x['px'])})" for x in Bk))
    if Sp: L.append("Поддержка: " + " · ".join(f"{fp(x['px'])} ({dist(x['px'])})" for x in Sp))
    L += ["", "<b>Рыночные показатели:</b>", metrics(info),
          f"RSI (1ч) — {r1:.1f} · RSI (5м) — {r5:.1f}" if r1 is not None and r5 is not None else ""]
    if E.get("PUMP_FOOTER"): L += ["", E["PUMP_FOOTER"]]
    return "\n".join(L).strip()[:1024]

_TAG = re.compile(r"<(?!/?(b|i|u|s|code|pre)>|a href=|/a>)")
def send_photo(path, text):
    tok, chat = E.get("PUMP_BOT_TOKEN") or E.get("TELEGRAM_BOT_TOKEN"), E.get("PUMP_CHAT_ID")
    if DRY or not (tok and chat):
        print("ТГ (тихо)>", text.replace("\n", " | "), flush=True); return False
    url = f"https://api.telegram.org/bot{tok}/sendPhoto"
    for mode, cap in (("HTML", _TAG.sub("&lt;", text)), (None, re.sub("<[^>]+>", "", text))):
        try:
            with open(path, "rb") as fh:
                data = {"chat_id": chat, "caption": cap}
                if mode: data["parse_mode"] = mode
                r = requests.post(url, data=data, files={"photo": fh}, timeout=30).json()
            if r.get("ok"): return True
            print("ТГ отклонил:", r.get("description"), flush=True)
        except Exception as e: print("ТГ ошибка", e, flush=True)
    return False


# ------------------------------------------------------------------ сборка одной карточки
def build(sym, info, ref, path):
    k = klines(sym, "60", 384); k5 = klines(sym, "5", 120)
    if len(k) < 60: return None
    lv = levels(k, info["px"])
    r1, r5 = card(sym, k, k5, info, lv, ref, path)
    return caption(sym, info, ref, lv, r1, r5), lv, r1, r5

def log(rec):
    with open(SIGLOG, "a") as fh: fh.write(json.dumps(rec, ensure_ascii=False) + "\n")


# ------------------------------------------------------------------ служба
def main():
    if "--card" in sys.argv or "--test" in sys.argv:
        flag = "--card" if "--card" in sys.argv else "--test"
        sym = sys.argv[sys.argv.index(flag) + 1].upper()
        sym = sym if sym.endswith("USDT") else sym + "USDT"
        info = tickers().get(sym)
        if not info: sys.exit(f"нет тикера {sym}")
        p = HOME / f"card_{sym}.png"; res = build(sym, info, info["p1h"] or info["px"], p)
        print(p, "\n" + (res[0] if res else "мало свечей"))
        if flag == "--test" and res: print("ТГ:", "отправлено" if send_photo(p, "🧪 Проверка\n\n" + res[0]) else "НЕ отправлено — проверь PUMP_BOT_TOKEN / PUMP_CHAT_ID и что бот есть в чате")
        return
    buf, sent = {}, deque()
    try: last = json.loads(STATE.read_text())
    except Exception: last = {}
    first = True
    print(f"pumpcard: памп ≥{PCT}% за {WIN} мин, оборот ≥{fusd(MIN_TURN)}, чат {'есть' if E.get('PUMP_CHAT_ID') else 'НЕ задан — тихий режим'}", flush=True)
    while True:
        t0 = time.time()
        try:
            tk = tickers()
            for sym, x in tk.items():
                q = buf.setdefault(sym, deque())
                if not q and x["p1h"]: q.append((t0 - 3600, x["p1h"]))
                q.append((t0, x["px"]))
                while q and q[0][0] < t0 - WIN * 60: q.popleft()
            if OFF.exists(): first = False; time.sleep(30); continue
            while sent and sent[0] < t0 - 600: sent.popleft()
            hits = []
            for sym, x in tk.items():
                q = buf[sym]; ref = min(p for _, p in q); top = max(p for _, p in q)
                pct = (x["px"] / ref - 1) * 100 if ref else 0
                if pct >= PCT and x["px"] >= top * 0.97 and x["turn"] >= MIN_TURN and t0 - last.get(sym, 0) > COOLDOWN * 3600:
                    hits.append((pct, sym, ref))
            hits.sort(reverse=True)
            if first and not DRY:
                for _, sym, _ in hits: last[sym] = t0  # на старте не заваливаем чат уже идущими пампами
                first = False; hits = []
            for pct, sym, ref in hits:
                if len(sent) >= MAXN: break
                path = HOME / "last.png"
                res = build(sym, tk[sym], ref, path)
                if not res: continue
                text, lv, r1, r5 = res
                ok = send_photo(path, text)
                last[sym] = t0; sent.append(t0)
                log(dict(t=int(t0), sym=sym, ref=ref, px=tk[sym]["px"], pct=round(pct, 2), r1=r1, r5=r5, turn=tk[sym]["turn"],
                         oi=tk[sym]["oi"], fr=tk[sym]["fr"], sent=ok, lv=[(x["kind"], x["px"]) for x in lv]))
                print(time.strftime("%H:%M"), sym, f"+{pct:.1f}%", "отправлено" if ok else "тихо", flush=True)
            if not DRY: STATE.write_text(json.dumps({s: v for s, v in last.items() if t0 - v < 86400}))
        except Exception as e:
            print("ошибка прохода:", e, flush=True)
        if DRY: return
        time.sleep(max(5, 30 - (time.time() - t0)))


if __name__ == "__main__":
    main()
