"""Обвал после перегрева: насколько хорошо мы его угадываем.

1) «Пружина вниз» (балл 0–100 из карточки монеты, по правилам) — калибровка: при каком балле как часто потом обвал,
   сколько настоящих обвалов балл поймал ЗАРАНЕЕ и за сколько часов.
2) Паттерны: лонг-сквиз без роста OI (цена +8% за 6ч, OI ≤ +2% — шорты прогорают, денег нет), он же + толпа
   переворачивается в лонги, поглощение (после +20% за сутки цена встала на объёме с верхними тенями).
3) Модель вероятности обвала (логистическая регрессия на 27 признаках): учим на первых 60% времени, проверяем на
   последних 40%, которые модель не видела. Сохраняется в /var/lib/pumpcard/dump_model.json — её берёт сканер терминала.

Обвал = лой следующих 24 ч ≤ −15% от закрытия часа. «Чистый» обвал = −15% наступило раньше, чем рост на +10% (шорт со
стопом +10% пережил бы вынос). Событие обвала (для «угадали заранее») = вершина (макс. ±12 ч), после которой за 24 ч
цена падает ≥ 20% от вершины.
Запуск: python3 dump_bt.py  (данные — кэш sqz_bt.py за ~29 дней Binance, обновляется если старше 6 ч)
"""
import gzip, json, math, os, sys, time
from pathlib import Path
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sqzmodel as M
import sqz_bt as SB

OUT = SB.OUT; CACHE = SB.CACHE
STEP, HZ, DROP, CLEAN_UP, EV_DROP = 2, 24, 0.15, 0.10, 0.20


def load_all():
    out = []
    for p in sorted(CACHE.glob("*.json.gz")):
        with gzip.open(p, "rt") as fh: D = json.load(fh)
        for key in ("oi", "crowd", "whale", "taker"): D[key] = {int(k): v for k, v in D[key].items()}
        D["fund"] = [tuple(x) for x in D["fund"]]
        if D["crowd"] and D["oi"] and D["sym"] != "BTCUSDT": out.append(D)
    return out


def build(coins):
    S, EV = [], []   # S: (coin, t, x, heur, burn, burn2, absorb, dn, up, clean)
    for ci, D in enumerate(coins):
        k = D["k"]; c = [x[4] for x in k]; rsi = M.rsi_series(c); n = len(k)
        t_first = min(D["crowd"]) + 24 * 3600
        for i in range(168, n - HZ - 1, STEP):
            if k[i][0] < t_first: continue
            f = M.features(D, i, rsi=rsi)
            if not f or f["crowd"] is None or f["oi24"] is None: continue
            cc = c[i]; fut = k[i + 1:i + 1 + HZ]
            dn = min(x[3] for x in fut) / cc - 1; up = max(x[2] for x in fut) / cc - 1
            clean = 0
            for x in fut:
                if x[2] >= cc * (1 + CLEAN_UP): break
                if x[3] <= cc * (1 - DROP): clean = 1; break
            b2 = 1 if f["burn"] == 1 and (f.get("dcrowd6") or 0) >= 0.03 else 0
            S.append((ci, f["t"], M.dump_x(f), M.dn_heur(f), f["burn"] or 0, b2, f["absorb"], dn, up, clean))
        # события: вершина ±12ч, после которой за 24ч падение ≥ 20%
        last = -1e18
        for i in range(180, n - HZ - 1):
            if k[i][0] < t_first: continue
            h = k[i][2]
            if h < max(x[2] for x in k[max(0, i - 12):i + 13]): continue
            if min(x[3] for x in k[i + 1:i + 1 + HZ]) <= h * (1 - EV_DROP) and k[i][0] - last >= 24 * 3600:
                EV.append((ci, k[i][0])); last = k[i][0]
    return S, EV


def lead(S, EV, alarm, t_lo=None):
    """Сколько событий поймано сигналом в окне [вершина−24ч, вершина+3ч] и за сколько часов до вершины."""
    by = {}
    for s, a in zip(S, alarm):
        if a: by.setdefault(s[0], []).append(s[1])
    got, leads, tot = 0, [], 0
    for ci, T in EV:
        if t_lo is not None and T < t_lo: continue
        tot += 1
        al = [t for t in by.get(ci, []) if T - 24 * 3600 <= t <= T + 3 * 3600]
        if al:
            got += 1; leads.append((T - min(al)) / 3600)
    leads.sort()
    return got, tot, (leads[len(leads) // 2] if leads else 0)


def logit_fit(X, y, lam=1.0, it=6):
    """Логистическая регрессия методом Ньютона (IRLS) с L2. X уже стандартизован."""
    n, d = len(X), len(X[0])
    w = [0.0] * (d + 1)
    for _ in range(it):
        H = [[0.0] * (d + 1) for _ in range(d + 1)]; g = [0.0] * (d + 1)
        for xi, yi in zip(X, y):
            z = w[0] + sum(a * b for a, b in zip(w[1:], xi)); z = max(-30, min(30, z))
            p = 1 / (1 + math.exp(-z)); r = p * (1 - p); e = p - yi
            row = [1.0] + xi
            for a in range(d + 1):
                ra = row[a]; g[a] += e * ra; ha = H[a]; rr = r * ra
                for b in range(a, d + 1): ha[b] += rr * row[b]
        for a in range(d + 1):
            for b in range(a): H[a][b] = H[b][a]
            if a: H[a][a] += lam; g[a] += lam * w[a]
        # решаем H·Δ = g (Гаусс)
        A = [H[a][:] + [g[a]] for a in range(d + 1)]
        for col in range(d + 1):
            piv = max(range(col, d + 1), key=lambda r_: abs(A[r_][col])); A[col], A[piv] = A[piv], A[col]
            pv = A[col][col] or 1e-12
            for r_ in range(col + 1, d + 1):
                fct = A[r_][col] / pv
                if fct:
                    for cc in range(col, d + 2): A[r_][cc] -= fct * A[col][cc]
        delta = [0.0] * (d + 1)
        for r_ in range(d, -1, -1):
            delta[r_] = (A[r_][d + 1] - sum(A[r_][cc] * delta[cc] for cc in range(r_ + 1, d + 1))) / (A[r_][r_] or 1e-12)
        w = [a - b for a, b in zip(w, delta)]
    return w


def standardize(rows):
    d = len(rows[0]); mu, sd = [], []
    for j in range(d):
        v = [r[j] for r in rows if r[j] is not None]
        m = sum(v) / len(v) if v else 0.0
        s_ = math.sqrt(sum((a - m) ** 2 for a in v) / len(v)) if v else 1.0
        mu.append(m); sd.append(s_ or 1.0)
    return mu, sd


def zx(x, mu, sd):
    return [(((v if v is not None else m) - m) / s_) for v, m, s_ in zip(x, mu, sd)]


def main():
    lock = OUT / "sqz_bt.running"; lock.write_text(str(os.getpid()))
    try: SB.fetch()
    finally: lock.unlink(missing_ok=True)
    print("строю выборку…", flush=True)
    coins = load_all(); S, EV = build(coins)
    N = len(S)
    if N < 2000: sys.exit(f"мало данных: {N}")
    ts = sorted(s[1] for s in S); t_split = ts[int(N * 0.6)]
    base = sum(s[7] <= -DROP for s in S) / N; base_c = sum(s[9] for s in S) / N
    span = (ts[-1] - ts[0]) / 86400
    L = []; o = L.append
    pc = lambda x: f"{x*100:.1f}%"
    o(f"ОБВАЛ ПОСЛЕ ПЕРЕГРЕВА · Binance · {len(coins)} монет · {span:.0f} дней · {N} точек (каждые {STEP} ч) · вершин с обвалом ≥20%: {len(EV)}")
    o(f"Цель: лой за {HZ}ч ≤ −{DROP*100:.0f}%. Обычный шанс {pc(base)}; «чисто» (раньше, чем +{CLEAN_UP*100:.0f}%) {pc(base_c)}")

    # 1) эвристика
    o(""); o("═" * 16 + " 1. «ПРУЖИНА ВНИЗ» (балл по правилам, без обучения) " + "═" * 16)
    o("  балл      точек   обвал −15%   чисто   во сколько раз чаще обычного")
    for lo_, hi_ in ((0, 20), (20, 40), (40, 50), (50, 60), (60, 70), (70, 101)):
        X = [s for s in S if lo_ <= s[3] < hi_]
        if not X: continue
        r = sum(s[7] <= -DROP for s in X) / len(X); rc = sum(s[9] for s in X) / len(X)
        o(f"  {lo_:>3}–{min(hi_,100):<3}  {len(X):7d}   {pc(r):>9}   {pc(rc):>6}   ×{r/base:.1f}")
    for thr in (50, 60, 70):
        al = [s[3] >= thr for s in S]; n_al = sum(al)
        prec = sum(1 for s, a in zip(S, al) if a and s[7] <= -DROP) / max(n_al, 1)
        got, tot, ld = lead(S, EV, al)
        o(f"  тревога при балле ≥ {thr}: срабатываний {n_al} · после неё обвал в {pc(prec)} · поймано вершин {got} из {tot} ({pc(got/max(tot,1))}) · медиана заранее {ld:.0f} ч")

    # 2) паттерны
    o(""); o("═" * 16 + " 2. ПАТТЕРНЫ ПЕРЕД ОБВАЛОМ " + "═" * 16)
    pats = [("лонг-сквиз без OI: цена 6ч ≥ +8%, OI 6ч ≤ +2%", lambda s: s[4] == 1),
            ("он же + толпа переворачивается в лонги (+3 п.п. за 6ч)", lambda s: s[5] == 1),
            ("поглощение: после +20% за сутки встала на объёме, верхние тени", lambda s: s[6] == 1),
            ("сквиз без OI ИЛИ поглощение", lambda s: s[4] == 1 or s[6] == 1),
            ("сквиз без OI + балл пружины ≥ 50", lambda s: s[4] == 1 and s[3] >= 50)]
    for lab, fn in pats:
        X = [s for s in S if fn(s)]
        if len(X) < 15: o(f"  {lab}: мало случаев ({len(X)})"); continue
        r = sum(s[7] <= -DROP for s in X) / len(X); rc = sum(s[9] for s in X) / len(X)
        upm = sorted(s[8] for s in X)[len(X) // 2]
        got, tot, ld = lead(S, EV, [fn(s) for s in S])
        o(f"  {lab}")
        o(f"     случаев {len(X)} · обвал {pc(r)} (×{r/base:.1f}) · чисто {pc(rc)} · медиана выноса вверх до обвала +{upm*100:.0f}% · поймано вершин {got}/{tot}, заранее {ld:.0f} ч")

    # 3) модель
    o(""); o("═" * 16 + " 3. МОДЕЛЬ ВЕРОЯТНОСТИ ОБВАЛА (учили на 60%, проверка на последних 40%) " + "═" * 16)
    tr = [s for s in S if s[1] < t_split - HZ * 3600]; te = [s for s in S if s[1] >= t_split]
    mu, sd = standardize([s[2] for s in tr])
    print(f"обучаю модель: {len(tr)} точек…", flush=True)
    w = logit_fit([zx(s[2], mu, sd) for s in tr], [1.0 if s[7] <= -DROP else 0.0 for s in tr])
    prob = lambda x: 1 / (1 + math.exp(-max(-30, min(30, w[0] + sum(a * b for a, b in zip(w[1:], zx(x, mu, sd)))))))
    P = [prob(s[2]) for s in te]
    bt = sum(s[7] <= -DROP for s in te) / max(len(te), 1)
    o(f"  проверочный период: {len(te)} точек, обычный шанс обвала {pc(bt)}")
    o("  модель говорит   точек   обвал на деле   чисто")
    for lo_, hi_ in ((0, .1), (.1, .2), (.2, .3), (.3, .5), (.5, .7), (.7, 1.01)):
        X = [(s, p) for s, p in zip(te, P) if lo_ <= p < hi_]
        if not X: continue
        r = sum(s[7] <= -DROP for s, _ in X) / len(X); rc = sum(s[9] for s, _ in X) / len(X)
        o(f"  {lo_*100:>3.0f}–{min(hi_,1)*100:<3.0f}%       {len(X):6d}   {pc(r):>12}   {pc(rc):>6}")
    test_stats = {}
    for thr in (0.4, 0.5, 0.6, 0.7):
        al = [p >= thr for p in P]; n_al = sum(al)
        prec = sum(1 for s, a in zip(te, al) if a and s[7] <= -DROP) / max(n_al, 1)
        precc = sum(1 for s, a in zip(te, al) if a and s[9]) / max(n_al, 1)
        got, tot, ld = lead(te, EV, al, t_lo=t_split)
        test_stats[str(thr)] = dict(n=n_al, prec=prec, clean=precc, got=got, tot=tot, lead=ld)
        o(f"  при вероятности ≥ {thr*100:.0f}%: точек с сигналом {n_al} · обвал случился в {pc(prec)} · чисто {pc(precc)} · поймано вершин {got} из {tot}, заранее {ld:.0f} ч")
    names = M.DUMP_FEATS
    imp = sorted(zip(names, w[1:]), key=lambda x: -abs(x[1]))[:10]
    o("  что сильнее всего толкает вероятность (вес; + к обвалу, − против): " + ", ".join(f"{a} {b:+.2f}" for a, b in imp))
    # финальная модель на всех данных — в сканер
    mu2, sd2 = standardize([s[2] for s in S])
    print("переобучаю на всех данных…", flush=True)
    w2 = logit_fit([zx(s[2], mu2, sd2) for s in S], [1.0 if s[7] <= -DROP else 0.0 for s in S])
    model = dict(b=w2[0], w=w2[1:], mu=mu2, sd=sd2, feats=names, drop=DROP, hz=HZ, base=base, made=int(time.time()),
                 days=round(span), coins=len(coins), test=test_stats)
    (OUT / "dump_model.json").write_text(json.dumps(model, ensure_ascii=False))
    s5 = test_stats.get("0.5", {})
    o(""); o("ИТОГ")
    o(f"  при вероятности ≥ 50% на непросмотренном периоде обвал −15% за сутки случился в {pc(s5.get('prec', 0))} сигналов,"
      f" «чисто» (раньше выноса +10%) — в {pc(s5.get('clean', 0))}; поймано {s5.get('got', 0)} из {s5.get('tot', 0)} вершин.")
    o("  Модель сохранена — сканер терминала показывает вероятность обвала по каждой монете (вкладка «Сквизы»).")
    o("  Осторожно: ~29 дней истории; на другом рынке точность может упасть. Проверяй по живым сигналам.")
    rep = "\n".join(L); (OUT / "dump_report.txt").write_text(rep); print("\n" + rep, flush=True)


if __name__ == "__main__":
    main()
