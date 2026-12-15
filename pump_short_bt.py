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
import bisect, json, os, random, sys, time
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
        if k[j][2] >= sl: return -(sl / e - 1) * 100 - COST, "стоп", mae
        if k[j][3] <= tp: return (1 - tp / e) * 100 - COST, "тейк", mae
    if last <= j0: return None
    return (1 - k[last - 1][4] / e) * 100 - COST, "время", mae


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


def coin(sym, t0, btc):
    k5 = kl(sym, "5", t0 - 86400); k1 = kl(sym, "60", t0 - 17 * 86400)
    if len(k5) < 2000 or len(k1) < 200: return []
    res, last_sig, turn = [], -1e18, 0.0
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
        for name, (tp, sl) in plans(L, e, ref, top).items():
            s = short_sim(k5, i + 1, e, tp, sl)
            if not s: continue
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


def passed(a):
    return bool(a["h1"] and a["h2"] and a["no10"] and a["h1"]["ev"] > 0 and a["h2"]["ev"] > 0 and a["no10"]["ev"] > 0)


def report(R, LV):
    L = []; o = L.append
    if not R: return "Сигналов нет"
    ts = sorted(r["t"] for r in R); mid = ts[len(ts) // 2]; span = max((ts[-1] - ts[0]) / 86400, 1)
    o(f"ШОРТ КАЖДОЙ КАРТОЧКИ ПАМПА · {DAYS} дн · сигналов {len(R)} (~{len(R)/span:.1f} в день) · монет {len({r['sym'] for r in R})}")
    o(f"Вход по открытию следующей 5м свечи (в среднем {sum(r['slip'] for r in R)/len(R):+.2f}% от цены карточки) · издержки {COST}% · выход по стопу/тейку или через 24ч")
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
