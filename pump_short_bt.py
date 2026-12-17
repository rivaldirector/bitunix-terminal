"""Бэктест: шортить КАЖДУЮ карточку пампа сразу, как она пришла в ТГ, со стопом/тейком по уровням с карточки.

Запуск на сервере (нужен доступ к Bybit):
  nohup python3 /opt/bitunix-terminal/pump_short_bt.py --days 60 > /var/lib/pumpcard/short_bt.txt 2>&1 &
  tail -f /var/lib/pumpcard/short_bt.txt
Повторный запуск продолжает с места остановки; --fresh — заново. Итог: /var/lib/pumpcard/short_report.txt

Сигнал — как у бота pumpcard: закрытие 5м свечи ≥ +7% от минимума последних 60 мин, у хая окна, оборот 24ч ≥ $300k,
по монете раз в 4 ч. Уровни — та же функция levels(), что рисует их на карточке, по часовым свечам на момент сигнала.
ВХОД: по открытию следующей 5м свечи (карточка приходит после закрытия сигнальной — так честнее, чем по закрытию).
Если в одной свече задеты и стоп, и тейк — считаем стоп. Издержки 0.15% на сделку. Не закрылась — выход через 24 ч.

Плюс отдельно — реальные карточки из журнала бота (/var/lib/pumpcard/signals.jsonl) с уровнями, которые были на них.
"""
import bisect, json, math, os, random, sys, time
from pathlib import Path
os.environ.setdefault("PUMP_ENV_FILE", "/etc/pumpcard.env")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import pumpcard as P
from pumpcard_bt import kl, hour_bars

DAYS = int(sys.argv[sys.argv.index("--days") + 1]) if "--days" in sys.argv else 60
OUT = Path(os.environ.get("BT_DIR", "/var/lib/pumpcard")); OUT.mkdir(parents=True, exist_ok=True)
TR, REP = OUT / "short_trades.jsonl", OUT / "short_report.txt"
PCT, MIN_TURN, COOL, COST, HOLD = 7.0, 300000.0, 4 * 3600, 0.15, 24 * 12
MIN_N = int(os.environ.get("BT_MIN_N", "30"))
random.seed(11)

# стопы и тейки: функция(уровни, вход, реф-цена пампа, хай пампа) → цена или None
STOPS = {
    "за R1 +0.5%":      lambda L, e, ref, top: L["R1"] * 1.005 if L["R1"] else None,
    "за R2 +0.5%":      lambda L, e, ref, top: L["R2"] * 1.005 if L["R2"] else None,
    "за хаем пампа +1%": lambda L, e, ref, top: top * 1.01,
    "+5%":              lambda L, e, ref, top: e * 1.05,
    "+10%":             lambda L, e, ref, top: e * 1.10,
    "+15%":             lambda L, e, ref, top: e * 1.15,
    "без стопа":        lambda L, e, ref, top: e * 100,
}
TAKES = {
    "S1 (поддержка)":       lambda L, e, ref, top: L["S1"],
    "пробитый уровень":     lambda L, e, ref, top: L["B"],
    "50% отката пампа":     lambda L, e, ref, top: e - (e - ref) * 0.5,
    "начало пампа":         lambda L, e, ref, top: ref,
    "−5%":                  lambda L, e, ref, top: e * 0.95,
    "−10%":                 lambda L, e, ref, top: e * 0.90,
    "без тейка (24ч)":      lambda L, e, ref, top: e * 0.0001,
}


def lv_dict(lv, px):
    R = sorted(v["px"] for v in lv if v["kind"] == "R" and v["px"] > px)
    S = sorted((v["px"] for v in lv if v["kind"] == "S" and v["px"] < px), reverse=True)
    B = [v["px"] for v in lv if v["kind"] == "B" and v["px"] < px]
    return dict(R1=R[0] if R else None, R2=R[1] if len(R) > 1 else None, S1=S[0] if S else None, B=max(B) if B else None)


def short_sim(k, j0, e, tp, sl):
    """Шорт с входом e по открытию свечи j0. (pnl%, исход, макс. вынос против %)"""
    n, mae = len(k), 0.0
    last = min(j0 + HOLD, n)
    for j in range(j0, last):
        mae = max(mae, (k[j][2] / e - 1) * 100)
        if k[j][2] >= sl: return -(sl / e - 1) * 100 - COST, "стоп", mae, j
        if k[j][3] <= tp: return (1 - tp / e) * 100 - COST, "тейк", mae, j
    if last <= j0: return None
    return (1 - k[last - 1][4] / e) * 100 - COST, "время", mae, last - 1


def plans(L, e, ref, top):
    out = {}
    for sn, sf in STOPS.items():
        sl = sf(L, e, ref, top)
        if not sl or sl <= e: continue
        for tn, tf in TAKES.items():
            tp = tf(L, e, ref, top)
            if not tp or tp >= e: continue
            out[f"{sn} | {tn}"] = (tp, sl)
    return out


def by_series(path, sym, t0, tkey, vkey, **q):
    """История Bybit по страницам назад от сейчас: [(t_sec, value)] по возрастанию."""
    out, end = {}, int(time.time() * 1000)
    for _ in range(20):
        r = P.get(path, category="linear", symbol=sym, endTime=end, limit=200, **q)
        rows = (r or {}).get("list") or []
        if not rows: break
        for y in rows: out[int(y[tkey]) // 1000] = float(y[vkey])
        oldest = min(int(y[tkey]) for y in rows)
        if oldest // 1000 <= t0 or len(rows) < 200: break
        end = oldest - 1
    return sorted(out.items())


def asof(ser, t):
    i = bisect.bisect_right([x[0] for x in ser], t) - 1 if ser else -1
    return ser[i][1] if i >= 0 else None


def rsi_last(c, n=14):
    return P.rsi(c[-(n * 10):], n) if len(c) > n else None


def coin(sym, t0, btc):
    k5 = kl(sym, "5", t0 - 86400); k1 = kl(sym, "60", t0 - 17 * 86400)
    if len(k5) < 2000 or len(k1) < 200: return []
    res, last_sig, turn = [], -1e18, 0.0
    fr = oi = None  # фандинг и OI грузим, только если у монеты есть сигналы
    for i, x in enumerate(k5):
        turn += x[5]
        if i >= 288: turn -= k5[i - 288][5]
        if i < 300 or x[0] < t0 or i >= len(k5) - 3: continue
        w = k5[i - 11:i + 1]; ref = min(y[3] for y in w); top = max(y[2] for y in w); px = x[4]
        if not ref or px / ref - 1 < PCT / 100 or px < top * 0.97 or turn < MIN_TURN or x[0] - last_sig < COOL: continue
        last_sig = x[0]
        hb = hour_bars(k1, k5, i)
        if len(hb) < 60: continue
        L = lv_dict(P.levels(hb, px), px)
        e = k5[i + 1][1]  # вход по открытию следующей свечи
        bi = bisect.bisect_right(btc[0], x[0]) - 1; bj = bisect.bisect_right(btc[0], x[0] - 7 * 86400) - 1
        b7 = (btc[1][bi] / btc[1][bj] - 1) * 100 if bi >= 0 and bj >= 0 else 0
        reg = "🔥" if b7 > 3 else "🧊" if b7 < -3 else "середина"
        r = dict(sym=sym, t=x[0], pct=round((px / ref - 1) * 100, 2), reg=reg, slip=round((e / px - 1) * 100, 3), p={})
        # ---- признаки в момент карточки (только прошлое)
        if fr is None:
            try: fr = by_series("funding/history", sym, t0 - 86400, "fundingRateTimestamp", "fundingRate")
            except Exception: fr = []
            try: oi = by_series("open-interest", sym, t0 - 2 * 86400, "timestamp", "openInterest", intervalTime="1h")
            except Exception: oi = []
        c1 = [b[4] for b in hb]; hi7 = max(b[2] for b in hb[-168:]); lo7 = min(b[3] for b in hb[-168:])
        ws = [y[5] for y in k5[i - 287:i - 11]]; vbase = (sum(ws) / len(ws) * 12) if ws else 0
        rng_ = x[2] - x[3]
        bars_up = next((j for j in range(12) if k5[i - j][3] <= ref * 1.0001), 11)
        oi_now, oi_1h, oi_24 = asof(oi, x[0]), asof(oi, x[0] - 3600), asof(oi, x[0] - 86400)
        b24i = bisect.bisect_right(btc[0], x[0] - 86400) - 1
        r["f"] = dict(
            pump=(px / ref - 1) * 100,
            ch24=(px / k5[i - 288][4] - 1) * 100,
            ch7d=(px / c1[-169] - 1) * 100 if len(c1) > 169 else None,
            from_lo7=(px / lo7 - 1) * 100, dd7=(px / hi7 - 1) * 100,
            rsi1h=rsi_last(c1), rsi5m=rsi_last([y[4] for y in k5[max(0, i - 200):i + 1]]),
            vspike=(sum(y[5] for y in w) / vbase) if vbase else None,
            mins=(bars_up + 1) * 5,
            wick=((x[2] - max(x[1], x[4])) / rng_ * 100) if rng_ else 0,
            r1=((L["R1"] / px - 1) * 100) if L["R1"] else None,
            s1=((1 - L["S1"] / px) * 100) if L["S1"] else None,
            broke=1 if L["B"] else 0,
            fund=(asof(fr, x[0]) or 0) * 100 if fr else None,
            oi1h=((oi_now / oi_1h - 1) * 100) if oi_now and oi_1h else None,
            oi24=((oi_now / oi_24 - 1) * 100) if oi_now and oi_24 else None,
            turn=turn / 1e6, hour=time.gmtime(x[0]).tm_hour,
            btc24=(btc[1][bi] / btc[1][b24i] - 1) * 100 if bi >= 0 and b24i >= 0 else None,
            btc7=b7)
        et = k5[i + 1][0]
        for name, (tp, sl) in plans(L, e, ref, top).items():
            s = short_sim(k5, i + 1, e, tp, sl)
            if not s: continue
            # фандинг за время сделки: шорт получает положительный и платит отрицательный (каждая выплата между входом и выходом)
            xt = k5[s[3]][0] + 300
            fpay = sum(v for tt, v in (fr or []) if et < tt <= xt) * 100
            s = (s[0] + fpay, s[1], s[2], s[3])
            # случайный шорт той же монеты с теми же % до стопа и тейка
            rnd = None
            if len(k5) > HOLD + 320:
                j = random.randrange(300, len(k5) - HOLD - 2); c = k5[j][1]
                rr = short_sim(k5, j, c, c * tp / e, c * sl / e)
                rnd = round(rr[0], 3) if rr else None
            r["p"][name] = (round(s[0], 3), s[1], round(s[2], 2), rnd)
        # просто вынос против: макс. рост за 24ч после входа
        r["mae24"] = round(max((y[2] / e - 1) * 100 for y in k5[i + 1:i + 1 + HOLD]), 2)
        r["mfe24"] = round(max((1 - y[3] / e) * 100 for y in k5[i + 1:i + 1 + HOLD]), 2)
        res.append(r)
    return res


def live():
    """Реальные карточки из журнала бота: те уровни, что были нарисованы."""
    p = OUT / "signals.jsonl"
    if not p.exists(): return []
    out = []
    for line in open(p):
        try: x = json.loads(line)
        except Exception: continue
        t = int(x["t"])
        if time.time() - t < 3600: continue
        k = kl(x["sym"], "5", t - 300)
        k = [y for y in k if y[0] >= (t // 300 + 1) * 300]  # первая свеча после прихода карточки
        if len(k) < 3: continue
        lv = [dict(kind=a, px=b) for a, b in x.get("lv", [])]
        px = float(x["px"]); L = lv_dict(lv, px); e = k[0][1]; ref = float(x["ref"])
        r = dict(sym=x["sym"], t=t, pct=x.get("pct"), p={})
        for name, (tp, sl) in plans(L, e, ref, px).items():
            s = short_sim(k, 0, e, tp, sl)
            if s: r["p"][name] = (round(s[0], 3), s[1], round(s[2], 2), None)
        r["mae24"] = round(max((y[2] / e - 1) * 100 for y in k[:HOLD]), 2)
        r["mfe24"] = round(max((1 - y[3] / e) * 100 for y in k[:HOLD]), 2)
        out.append(r)
    return out


def st(p):
    if not p: return None
    w = [x for x in p if x > 0]; l = [x for x in p if x <= 0]
    aw = sum(w) / len(w) if w else 0; al = -sum(l) / len(l) if l else 0
    eq = pk = dd = 0.0
    for x in p: eq += x; pk = max(pk, eq); dd = min(dd, eq - pk)
    return dict(n=len(p), wr=len(w) / len(p) * 100, aw=aw, al=al, rr=aw / al if al else 0, ev=sum(p) / len(p),
                pf=sum(w) / -sum(l) if l and sum(l) else 99, sum=sum(p), dd=dd)


def f(s):
    if not s: return "нет сделок"
    return (f"n={s['n']:4d} · винрейт {s['wr']:4.1f}% · RR {s['rr']:.2f} (+{s['aw']:.1f}% / −{s['al']:.1f}%) · "
            f"на сделку {s['ev']:+.2f}% · PF {s['pf']:.2f} · сумма {s['sum']:+.0f}% · просадка {s['dd']:.0f}%")


def q(a, p):
    a = sorted(a); return a[min(len(a) - 1, int(len(a) * p))] if a else 0


FEAT = {"pump": "памп за час, %", "ch24": "цена за 24ч, %", "ch7d": "цена за 7д, %", "from_lo7": "над лоем 7д, %",
        "dd7": "от хая 7д, %", "rsi1h": "RSI 1ч", "rsi5m": "RSI 5м", "vspike": "объём часа / средний", "mins": "памп за, мин",
        "wick": "верхняя тень сигн. свечи, %", "r1": "до R1, %", "s1": "до S1, %", "fund": "фандинг, %", "oi1h": "OI за 1ч, %",
        "oi24": "OI за 24ч, %", "turn": "оборот 24ч, $M", "btc24": "BTC за 24ч, %", "btc7": "BTC за 7д, %"}


def filters(R, rows, mid):
    """Сравнение: шорт каждой карточки vs шорт только при условиях. Пороги — квартили признака."""
    L = []; o = L.append
    R = [r for r in R if r.get("f")]
    if len(R) < 80: return "ФИЛЬТРЫ: мало сигналов с признаками (перезапусти с --fresh)"
    span = max((max(r["t"] for r in R) - min(r["t"] for r in R)) / 86400, 1)
    anchors = [a["name"] for a in rows[:3]]
    if "без стопа | без тейка (24ч)" not in anchors: anchors.append("без стопа | без тейка (24ч)")
    conds = []
    for k, lab in FEAT.items():
        v = sorted(r["f"][k] for r in R if r["f"].get(k) is not None)
        if len(v) < 60: continue
        for qq in (0.25, 0.5, 0.75):
            th = v[int(len(v) * qq)]
            conds.append((f"{lab} ≥ {th:.4g}", lambda r, k=k, th=th: r["f"].get(k) is not None and r["f"][k] >= th))
            conds.append((f"{lab} < {th:.4g}", lambda r, k=k, th=th: r["f"].get(k) is not None and r["f"][k] < th))
    conds.append(("пробил уровень (есть пунктир)", lambda r: r["f"]["broke"] == 1))
    conds.append(("не пробил уровень", lambda r: r["f"]["broke"] == 0))
    for g in ("🔥", "середина", "🧊"): conds.append((f"BTC режим {g}", lambda r, g=g: r["reg"] == g))
    o("═" * 22 + " ШОРТ ВСЕГО ПОДРЯД vs ШОРТ ПО ФИЛЬТРАМ " + "═" * 22)
    o("Пороги — квартили признака по всем сигналам. Фильтр засчитан (✅), если он в плюсе в ОБЕИХ половинах периода и без 10 лучших сделок.")
    best_all = []
    for an in anchors:
        base = [r for r in R if an in r["p"]]
        if len(base) < 60: continue
        sb = st([r["p"][an][0] for r in base])
        o(""); o(f"■ стоп | тейк: {an}")
        o(f"  ВСЕ СИГНАЛЫ      {f(sb)} · {len(base)/span:.1f} сделок в день")
        res = []
        for lab, fn in conds:
            X = [r for r in base if fn(r)]
            if len(X) < max(40, len(base) // 12): continue
            p = [r["p"][an][0] for r in X]; s_ = st(p)
            h1 = st([r["p"][an][0] for r in X if r["t"] < mid]); h2 = st([r["p"][an][0] for r in X if r["t"] >= mid])
            n10 = st(sorted(p)[:-10]) if len(p) > 20 else None
            ok = bool(h1 and h2 and n10 and h1["ev"] > 0 and h2["ev"] > 0 and n10["ev"] > 0)
            res.append((s_["ev"], lab, fn, s_, h1, h2, ok))
        res.sort(key=lambda x: -x[0])
        o("  лучшие одиночные фильтры:")
        for ev, lab, fn, s_, h1, h2, ok in res[:10]:
            o(f"  {'✅' if ok else '  '} {lab:<34} {f(s_)} · половины {h1['ev']:+.2f}% / {h2['ev']:+.2f}% · {s_['n']/span:.1f}/день")
        # пары из 12 лучших одиночных
        top = [x for x in res[:12]]
        pairs = []
        for a_ in range(len(top)):
            for b_ in range(a_ + 1, len(top)):
                la, fa = top[a_][1], top[a_][2]; lb, fb = top[b_][1], top[b_][2]
                if la.split(" ")[0] == lb.split(" ")[0]: continue
                X = [r for r in base if fa(r) and fb(r)]
                if len(X) < 30: continue
                p = [r["p"][an][0] for r in X]; s_ = st(p)
                h1 = st([r["p"][an][0] for r in X if r["t"] < mid]); h2 = st([r["p"][an][0] for r in X if r["t"] >= mid])
                n10 = st(sorted(p)[:-10]) if len(p) > 20 else None
                ok = bool(h1 and h2 and n10 and h1["ev"] > 0 and h2["ev"] > 0 and n10["ev"] > 0)
                pairs.append((s_["ev"], f"{la} + {lb}", s_, h1, h2, ok))
        pairs.sort(key=lambda x: -x[0])
        if pairs:
            o("  лучшие пары:")
            for ev, lab, s_, h1, h2, ok in pairs[:6]:
                o(f"  {'✅' if ok else '  '} {lab:<60} {f(s_)} · половины {h1['ev']:+.2f}% / {h2['ev']:+.2f}% · {s_['n']/span:.1f}/день")
        cand = [x for x in res if x[6]] + [(p[0], p[1], None, p[2], p[3], p[4], p[5]) for p in pairs if p[5]]
        if cand:
            b = max(cand, key=lambda x: x[3]["ev"] * math.sqrt(x[3]["n"]))
            best_all.append((an, sb, b))
    if best_all:
        o(""); o("★ ИТОГ: ВСЁ ПОДРЯД → ЛУЧШИЙ УСТОЙЧИВЫЙ ФИЛЬТР (баланс доходности и числа сделок)")
        for an, sb, b in best_all:
            s_ = b[3]
            o(f"  {an}")
            o(f"     всё подряд:  винрейт {sb['wr']:.0f}% · RR {sb['rr']:.2f} · на сделку {sb['ev']:+.2f}% · PF {sb['pf']:.2f} · сумма {sb['sum']:+.0f}% · просадка {sb['dd']:.0f}%")
            o(f"     с фильтром:  винрейт {s_['wr']:.0f}% · RR {s_['rr']:.2f} · на сделку {s_['ev']:+.2f}% · PF {s_['pf']:.2f} · сумма {s_['sum']:+.0f}% · просадка {s_['dd']:.0f}% · n={s_['n']}")
            o(f"     фильтр: {b[1]}")
    o(""); o("Осторожно: перебор сотен фильтров находит и случайные. Верить стоит тем, что с ✅ и с большим n; проверять дальше — на новых карточках.")
    return "\n".join(L)


def passed(a):
    return bool(a["h1"] and a["h2"] and a["no10"] and a["h1"]["ev"] > 0 and a["h2"]["ev"] > 0 and a["no10"]["ev"] > 0)


def report(R, LV):
    L = []; o = L.append
    if not R: return "Сигналов нет"
    ts = sorted(r["t"] for r in R); mid = ts[len(ts) // 2]; span = max((ts[-1] - ts[0]) / 86400, 1)
    o(f"ШОРТ КАЖДОЙ КАРТОЧКИ ПАМПА · {DAYS} дн · сигналов {len(R)} (~{len(R)/span:.1f} в день) · монет {len({r['sym'] for r in R})}")
    o(f"Вход по открытию следующей 5м свечи (в среднем {sum(r['slip'] for r in R)/len(R):+.2f}% от цены карточки) · издержки {COST}% + ФАНДИНГ за каждую выплату в сделке · выход по стопу/тейку или через 24ч")
    mae = [r["mae24"] for r in R]; mfe = [r["mfe24"] for r in R]
    o(""); o("КУДА ХОДИТ ЦЕНА ЗА 24 Ч ПОСЛЕ ВХОДА В ШОРТ:")
    o(f"  вынос против (рост): медиана +{q(mae,.5):.1f}% · у 25% монет ≥ +{q(mae,.75):.1f}% · у 10% ≥ +{q(mae,.9):.1f}% · у 5% ≥ +{q(mae,.95):.1f}%")
    o(f"  ход в пользу (падение): медиана −{q(mfe,.5):.1f}% · у 25% ≥ −{q(mfe,.75):.1f}% · у 10% ≥ −{q(mfe,.9):.1f}%")
    names = sorted({n for r in R for n in r["p"]})
    rows = []
    for n in names:
        X = [(r["t"], r["reg"], *r["p"][n]) for r in R if n in r["p"]]
        if len(X) < MIN_N: continue
        X.sort()
        a = st([x[2] for x in X]); a["name"] = n; a["cov"] = len(X) / len(R) * 100
        a["h1"] = st([x[2] for x in X if x[0] < mid]); a["h2"] = st([x[2] for x in X if x[0] >= mid])
        a["no10"] = st([x[2] for x in sorted(X, key=lambda x: -x[2])[10:]])
        a["rnd"] = st([x[5] for x in X if x[5] is not None])
        a["reg"] = {g: st([x[2] for x in X if x[1] == g]) for g in ("🔥", "середина", "🧊")}
        a["out"] = {k: sum(1 for x in X if x[3] == k) for k in ("тейк", "стоп", "время")}
        rows.append(a)
    rows.sort(key=lambda a: -a["ev"])
    o(""); o(f"ВАРИАНТЫ СТОПА | ТЕЙКА — 20 лучших из {len(rows)} (сортировка по результату на сделку):")
    for a in rows[:20]:
        ok = passed(a) and (not a["rnd"] or a["ev"] > a["rnd"]["ev"])
        o(f"{'✅' if ok else '  '} {a['name']:<38} {f(a)}" + (f" · охват {a['cov']:.0f}%" if a["cov"] < 95 else ""))
    worst = rows[-1] if rows else None
    if worst: o(f"   худший: {worst['name']} — на сделку {worst['ev']:+.2f}%")
    plain = next((a for a in rows if a["name"] == "без стопа | без тейка (24ч)"), None)
    if plain: o(f"   просто шорт и выход через 24ч без стопа: {f(plain)}")
    best = [a for a in rows if passed(a)][:3]
    for a in best or rows[:1]:
        o(""); o(f"■ {a['name']}")
        o(f"  всего        {f(a)}")
        o(f"  исходы       тейк {a['out']['тейк']} · стоп {a['out']['стоп']} · по времени {a['out']['время']}")
        o(f"  1-я половина {f(a['h1'])}"); o(f"  2-я половина {f(a['h2'])}")
        o(f"  без топ-10   {f(a['no10'])}")
        for g, s in a["reg"].items():
            if s: o(f"  BTC {g:9s} {f(s)}")
        if a["rnd"]: o(f"  случайный шорт с теми же % стопа и тейка: на сделку {a['rnd']['ev']:+.2f}%, винрейт {a['rnd']['wr']:.0f}%")
    if not best:
        o(""); o("Ни один вариант не прошёл проверку (плюс в обеих половинах и без 10 лучших сделок) — слепой шорт каждой карточки не работает.")
    o(""); o(filters(R, rows, mid))
    if LV:
        o(""); o(f"РЕАЛЬНЫЕ КАРТОЧКИ ИЗ БАРАКУДЫ: {len(LV)} шт (с уровнями, что были на них)")
        o(f"  вынос против за 24ч: медиана +{q([r['mae24'] for r in LV],.5):.1f}%, у 25% ≥ +{q([r['mae24'] for r in LV],.75):.1f}% · ход в пользу: медиана −{q([r['mfe24'] for r in LV],.5):.1f}%")
        names_lv = [a["name"] for a in (best or rows[:5])] or sorted({n for r in LV for n in r["p"]})[:8]
        for n in names_lv:
            p = [r["p"][n][0] for r in LV if n in r["p"]]
            if p: o(f"  {n:<38} {f(st(p))}")
    o(""); o("Как читать: ✅ — в плюсе в обеих половинах, без 10 лучших сделок и лучше случайного шорта. «На сделку» — средний % от входа")
    o("после издержек, без плеча. Просадка — худшая серия подряд в сумме % (при входе одной и той же суммой).")
    return "\n".join(L)


def main():
    if "--fresh" in sys.argv and TR.exists(): TR.unlink()
    done = set()
    if TR.exists():
        for line in open(TR):
            try: done.add(json.loads(line)["_sym"])
            except Exception: pass
    t0 = int(time.time()) - DAYS * 86400
    print(f"Шорт-бэктест {DAYS} дн: список монет…", flush=True)
    syms = sorted(s for s, x in P.tickers().items() if x["turn"] >= MIN_TURN)
    b = kl("BTCUSDT", "60", t0 - 8 * 86400); btc = ([x[0] for x in b], [x[4] for x in b])
    print(f"монет {len(syms)}, готово {len(done)}", flush=True)
    import threading, concurrent.futures as cf
    lock, cnt = threading.Lock(), [len(done)]
    def one(s):
        try: r = coin(s, t0, btc)
        except Exception as e: print(s, "ошибка", e, flush=True); return
        with lock:
            with open(TR, "a") as fh: fh.write(json.dumps({"_sym": s, "r": r}, ensure_ascii=False) + "\n")
            cnt[0] += 1
            if cnt[0] % 10 == 0 or cnt[0] == len(syms): print(f"{cnt[0]}/{len(syms)} монет · {time.strftime('%H:%M')}", flush=True)
    with cf.ThreadPoolExecutor(4) as ex: list(ex.map(one, [s for s in syms if s not in done]))
    R = []
    for line in open(TR):
        try: R += json.loads(line)["r"]
        except Exception: pass
    print("реальные карточки из журнала…", flush=True)
    try: LV = live()
    except Exception as e: print("журнал:", e); LV = []
    rep = report(R, LV); REP.write_text(rep); print("\n" + rep, flush=True)


if __name__ == "__main__":
    main()
