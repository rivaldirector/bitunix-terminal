"""Бэктест: торговать пампы по уровням бота pumpcard — выгодно или нет?

Запуск на сервере (Bybit должен быть доступен):
  nohup python3 /opt/bitunix-terminal/pumpcard_bt.py --days 60 > /var/lib/pumpcard/bt.txt 2>&1 &
  tail -f /var/lib/pumpcard/bt.txt
Повторный запуск продолжает с места остановки (готовые монеты в /var/lib/pumpcard/bt_trades.jsonl). --fresh — заново.

Сигнал — как у бота: закрытие 5м свечи ≥ +7% от минимума последних 60 мин, у хая окна (не ниже −3%), оборот 24ч ≥ $300k,
по монете раз в 4 ч. Уровни — функция levels() из pumpcard.py по часовым свечам, известным НА МОМЕНТ сигнала
(закрытые часы + текущий неполный час из 5м). Вход по закрытию свечи сигнала (без подглядывания).

Стратегии (выход: тейк / стоп / по времени через 48 ч; если в одной свече задеты и стоп, и тейк — считаем стоп):
  A  ЛОНГ сразу        тейк = ближнее сопротивление R1, стоп = ближняя поддержка S1
  B  ШОРТ сразу        тейк = S1, стоп = R1
  C  ШОРТ от R1        лимитка на продажу по R1 в течение 24 ч; стоп = R2 (если ≤ R1+10%) иначе R1+4%; тейк = S1
  D  ЛОНГ от S1        лимитка на покупку по S1 в течение 24 ч; стоп = S2 (если ≥ S1−10%) иначе S1−4%; тейк = R1
Издержки: 0.15% на сделку (комиссии + проскальзывание).
Проверки: две половины периода, без 10 лучших сделок, режим рынка по BTC за 7 дней (🔥 > +3%, 🧊 < −3%, середина),
случайный вход: та же монета, то же направление, те же расстояния до стопа и тейка в %, 3 случайных момента на сигнал.
"""
import json, os, random, sys, time, bisect
from pathlib import Path
os.environ.setdefault("PUMP_ENV_FILE", "/etc/pumpcard.env")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import pumpcard as P

DAYS = int(sys.argv[sys.argv.index("--days") + 1]) if "--days" in sys.argv else 60
OUT = Path(os.environ.get("BT_DIR", "/var/lib/pumpcard")); OUT.mkdir(parents=True, exist_ok=True)
TR, REP = OUT / "bt_trades.jsonl", OUT / "bt_report.txt"
PCT, MIN_TURN, COOL = 7.0, 300000.0, 4 * 3600
COST, HOLD, WAIT = 0.15, 48 * 12, 24 * 12
random.seed(7)


def kl(sym, interval, start):
    """Свечи [t_sec, o, h, l, c, turnover] от start (сек) до сейчас, постранично назад по 1000."""
    out, end = {}, int(time.time() * 1000)
    while True:
        r = P.get("kline", category="linear", symbol=sym, interval=interval, end=end, limit=1000)
        if not r or not r.get("list"): break
        rows = r["list"]
        for y in rows: out[int(y[0]) // 1000] = [int(y[0]) // 1000, float(y[1]), float(y[2]), float(y[3]), float(y[4]), float(y[6])]
        oldest = min(int(y[0]) for y in rows) // 1000
        if oldest <= start or len(rows) < 1000: break
        end = oldest * 1000 - 1
    return [out[t] for t in sorted(out) if t >= start]


def sim(k, i0, side, tp, sl, limit=None):
    """side +1 лонг / −1 шорт. Возврат (pnl%, исход) или None (лимитка не исполнилась)."""
    n = len(k); H = lambda j: k[j][2]; L = lambda j: k[j][3]
    entry, start, fill_bar = k[i0][4], i0 + 1, None
    if limit is not None:
        for j in range(i0 + 1, min(i0 + 1 + WAIT, n)):
            if (side < 0 and H(j) >= limit) or (side > 0 and L(j) <= limit): fill_bar = j; break
        if fill_bar is None: return None
        entry, start = limit, fill_bar
    pnl = lambda px: side * (px / entry - 1) * 100 - COST
    last = min(start + HOLD, n)
    for j in range(start, last):
        if (side < 0 and H(j) >= sl) or (side > 0 and L(j) <= sl): return pnl(sl), "стоп"
        if j == fill_bar: continue  # в свече исполнения лимитки тейк не засчитываем
        if (side < 0 and L(j) <= tp) or (side > 0 and H(j) >= tp): return pnl(tp), "тейк"
    if last <= start: return None
    return pnl(k[last - 1][4]), "время"


def hour_bars(k1, k5, i):
    """Часовые свечи на момент закрытия 5м свечи i: закрытые часы + неполный текущий."""
    te = k5[i][0] + 300; hs = te // 3600 * 3600
    t1 = [x[0] for x in k1]
    j = bisect.bisect_left(t1, hs)          # часы с началом < hs — закрыты
    bars = [list(x) for x in k1[max(0, j - 383):j]]
    if te > hs:
        part = [x for x in k5[max(0, i - 12):i + 1] if x[0] >= hs]
        if part: bars.append([hs, part[0][1], max(x[2] for x in part), min(x[3] for x in part), part[-1][4], sum(x[5] for x in part)])
    return bars


def coin(sym, t0, btc):
    k5 = kl(sym, "5", t0 - 86400); k1 = kl(sym, "60", t0 - 17 * 86400)
    if len(k5) < 2000 or len(k1) < 200: return []
    trades, last_sig, turn = [], -1e18, 0.0
    for i, x in enumerate(k5):
        turn += x[5]
        if i >= 288: turn -= k5[i - 288][5]
        if i < 300 or x[0] < t0 or i >= len(k5) - 2: continue
        w = k5[i - 11:i + 1]; ref = min(y[3] for y in w); top = max(y[2] for y in w); px = x[4]
        if not ref or px / ref - 1 < PCT / 100 or px < top * 0.97 or turn < MIN_TURN or x[0] - last_sig < COOL: continue
        last_sig = x[0]
        hb = hour_bars(k1, k5, i)
        if len(hb) < 60: continue
        lv = P.levels(hb, px)
        R = sorted([v["px"] for v in lv if v["kind"] == "R"]); S = sorted([v["px"] for v in lv if v["kind"] == "S"], reverse=True)
        bi = bisect.bisect_right(btc[0], x[0]) - 1; bj = bisect.bisect_right(btc[0], x[0] - 7 * 86400) - 1
        b7 = (btc[1][bi] / btc[1][bj] - 1) * 100 if bi >= 0 and bj >= 0 else 0
        reg = "🔥" if b7 > 3 else "🧊" if b7 < -3 else "середина"
        base = dict(sym=sym, t=x[0], pct=round((px / ref - 1) * 100, 2), reg=reg)
        plans = []
        if R and S:
            plans.append(("A", +1, R[0], S[0], None))
            plans.append(("B", -1, S[0], R[0], None))
        if R and S:
            r2 = R[1] if len(R) > 1 and R[1] <= R[0] * 1.10 else R[0] * 1.04
            plans.append(("C", -1, S[0], r2, R[0]))
            s2 = S[1] if len(S) > 1 and S[1] >= S[0] * 0.90 else S[0] * 0.96
            plans.append(("D", +1, R[0], s2, S[0]))
        for name, side, tp, sl, lim in plans:
            res = sim(k5, i, side, tp, sl, lim)
            if not res: continue
            e = lim or px
            rr = abs(tp / e - 1) / abs(sl / e - 1) if sl != e else 0
            # случайный вход: те же % до тейка и стопа, 3 случайных момента этой монеты
            rnd = []
            for _ in range(3):
                j = random.randrange(300, len(k5) - HOLD - 2) if len(k5) > HOLD + 310 else None
                if j is None: break
                c = k5[j][4]; tpj = c * tp / e; slj = c * sl / e
                rj = sim(k5, j, side, tpj, slj)
                if rj: rnd.append(round(rj[0], 3))
            trades.append(dict(base, s=name, pnl=round(res[0], 3), out=res[1], rr=round(rr, 2), tp=round((tp / e - 1) * 100, 2),
                               sl=round((sl / e - 1) * 100, 2), rnd=rnd))
    return trades


def stats(ts):
    if not ts: return None
    p = [t["pnl"] for t in ts]; w = [x for x in p if x > 0]; l = [x for x in p if x <= 0]
    aw = sum(w) / len(w) if w else 0; al = -sum(l) / len(l) if l else 0
    return dict(n=len(p), wr=len(w) / len(p) * 100, aw=aw, al=al, rr=aw / al if al else 0, ev=sum(p) / len(p), sum=sum(p),
                pf=sum(w) / -sum(l) if l and sum(l) else 0)

def fmt(s):
    if not s: return "нет сделок"
    return f"n={s['n']:4d} винрейт {s['wr']:4.1f}% · ср.плюс +{s['aw']:.2f}% · ср.минус −{s['al']:.2f}% · RR {s['rr']:.2f} · на сделку {s['ev']:+.2f}% · PF {s['pf']:.2f}"

NAMES = {"A": "A ЛОНГ сразу (тейк R1, стоп S1)", "B": "B ШОРТ сразу (тейк S1, стоп R1)",
         "C": "C ШОРТ лимиткой от R1 (стоп R2/+4%, тейк S1)", "D": "D ЛОНГ лимиткой от S1 (стоп S2/−4%, тейк R1)"}

def report(T):
    L = []; P_ = lambda s="": L.append(s)
    if not T: P_("Сделок нет"); return "\n".join(L)
    t_all = sorted(t["t"] for t in T); mid = t_all[len(t_all) // 2]
    sig = len({(t["sym"], t["t"]) for t in T})
    span = (t_all[-1] - t_all[0]) / 86400 or 1
    P_(f"БЭКТЕСТ ПАМПОВ ПО УРОВНЯМ БОТА · {DAYS} дн · сигналов {sig} (~{sig / span:.1f} в день) · монет {len({t['sym'] for t in T})}")
    P_(f"Издержки {COST}% на сделку · выход по тейку/стопу/48 ч · период {time.strftime('%d.%m', time.gmtime(t_all[0]))}–{time.strftime('%d.%m', time.gmtime(t_all[-1]))}")
    for s in "ABCD":
        X = [t for t in T if t["s"] == s]
        if not X: continue
        st = stats(X); rnd = [r for t in X for r in t["rnd"]]
        rr_plan = sorted(t["rr"] for t in X)[len(X) // 2]
        P_(); P_(f"■ {NAMES[s]}")
        P_(f"  всего        {fmt(st)}")
        P_(f"  план         RR по уровням (медиана) {rr_plan:.2f} · тейк {sorted(t['tp'] for t in X)[len(X)//2]:+.1f}% · стоп {sorted(t['sl'] for t in X)[len(X)//2]:+.1f}%"
           + (f" · лимитка исполнилась у {len(X)} из {sig} сигналов" if s in "CD" else ""))
        P_(f"  исходы       тейк {sum(t['out']=='тейк' for t in X)} · стоп {sum(t['out']=='стоп' for t in X)} · по времени {sum(t['out']=='время' for t in X)}")
        P_(f"  1-я половина {fmt(stats([t for t in X if t['t'] < mid]))}")
        P_(f"  2-я половина {fmt(stats([t for t in X if t['t'] >= mid]))}")
        top = sorted(X, key=lambda t: -t["pnl"])[10:]
        P_(f"  без топ-10   {fmt(stats(top))}")
        for rg in ("🔥", "середина", "🧊"):
            Y = [t for t in X if t["reg"] == rg]
            if Y: P_(f"  {rg:9s}    {fmt(stats(Y))}")
        if rnd: P_(f"  случайный    n={len(rnd)} на сделку {sum(rnd)/len(rnd):+.2f}% · винрейт {sum(r > 0 for r in rnd)/len(rnd)*100:.1f}%  ← уровни должны быть лучше этого")
    P_(); P_("Как читать: «на сделку» — средний результат в % от входа после издержек; > 0 и в обеих половинах, без топ-10 и лучше случайного — значит работает.")
    return "\n".join(L)


def main():
    if "--fresh" in sys.argv and TR.exists(): TR.unlink()
    done = set()
    if TR.exists():
        for line in open(TR):
            try: done.add(json.loads(line)["_sym"])
            except Exception: pass
    t0 = int(time.time()) - DAYS * 86400
    print(f"Бэктест {DAYS} дн: загружаю список монет…", flush=True)
    tk = P.tickers()
    syms = sorted(s for s, x in tk.items() if x["turn"] >= MIN_TURN)
    b = kl("BTCUSDT", "60", t0 - 8 * 86400); btc = ([x[0] for x in b], [x[4] for x in b])
    print(f"монет {len(syms)}, уже готово {len(done)}", flush=True)
    import threading, concurrent.futures as cf
    lock, cnt, todo = threading.Lock(), [len(done)], [s for s in syms if s not in done]
    def one(s):
        try: tr = coin(s, t0, btc)
        except Exception as e: print(s, "ошибка", e, flush=True); return
        with lock:
            with open(TR, "a") as fh: fh.write(json.dumps({"_sym": s, "trades": tr}, ensure_ascii=False) + "\n")
            cnt[0] += 1
            if cnt[0] % 10 == 0 or cnt[0] == len(syms): print(f"{cnt[0]}/{len(syms)} монет · {time.strftime('%H:%M')}", flush=True)
    with cf.ThreadPoolExecutor(4) as ex: list(ex.map(one, todo))
    T = []
    for line in open(TR):
        try: T += json.loads(line)["trades"]
        except Exception: pass
    rep = report(T); REP.write_text(rep)
    print("\n" + rep, flush=True)


if __name__ == "__main__":
    main()
