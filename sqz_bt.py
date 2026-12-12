"""Бэктест взвода в обе стороны: какие связки индикаторов кратно повышают шанс сквиза вверх (+20% за 24 ч)
и отката вниз (−15% за 24 ч).

Запуск на сервере:
  nohup python3 /opt/bitunix-terminal/sqz_bt.py > /var/lib/pumpcard/sqz_bt.txt 2>&1 &
  tail -f /var/lib/pumpcard/sqz_bt.txt
Данные кэшируются в /var/lib/pumpcard/sqz_cache — повторный запуск только пересчитывает (--refetch — скачать заново).
Итог: /var/lib/pumpcard/sqz_report.txt и sqz_model.json (лучший набор — его использует сканер во вкладке «Сквизы»).

Метод: монеты Binance USDT-M с оборотом ≥ $2M, ~29 дней (дальше Binance не хранит толпу/китов/OI по часам).
Точка проверки — закрытие каждого 4-го часа. Признаки — только из прошлого. Цель: хай следующих 24 ч ≥ +20% от закрытия.
Перебор связок 1–4 условий (не больше одного условия из семейства). Отбор: ≥ 40 точек и ≥ 15 разных эпизодов
(эпизод — монета, точки ближе 24 ч склеены), в обеих половинах периода шанс ≥ 1.5× обычного. Ранжирование — по нижней
границе 95% доверительного интервала шанса (Вильсон): так набор с 3 удачами из 4 не обгоняет 40 из 200.
"""
import gzip, itertools, json, math, os, sys, time
from pathlib import Path
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sqzmodel as M

OUT = Path(os.environ.get("BT_DIR", "/var/lib/pumpcard")); OUT.mkdir(parents=True, exist_ok=True)
CACHE = OUT / "sqz_cache"; CACHE.mkdir(exist_ok=True)
HOURS, STEP, TGT, TGT_S, HZ = 29 * 24, 4, 0.20, 0.15, 24
MIN_QV = float(os.environ.get("SQZ_MIN_QV", "2e6"))


def fetch():
    syms = M.universe(MIN_QV)
    if "BTCUSDT" not in syms: syms.append("BTCUSDT")
    print(f"монет {len(syms)} (оборот ≥ ${MIN_QV/1e6:.0f}M) · ~{len(syms)*3.5/60:.0f} мин на загрузку", flush=True)
    for n, s in enumerate(syms, 1):
        p = CACHE / f"{s}.json.gz"
        if p.exists() and "--refetch" not in sys.argv and time.time() - p.stat().st_mtime < 6 * 3600: continue
        try: D = M.load(s, HOURS)
        except M.Blocked as e: sys.exit(f"СТОП: {e}. Бэктест нужно запускать там, где доступен Binance.")
        except Exception as e: print(s, "ошибка", e, flush=True); continue
        if D:
            with gzip.open(p, "wt") as fh: json.dump(D, fh)
        if n % 20 == 0 or n == len(syms): print(f"{n}/{len(syms)} · {time.strftime('%H:%M')}", flush=True)
    return syms


def samples():
    S = []  # (sym_idx, t, features, up, dn)
    files = sorted(CACHE.glob("*.json.gz"))
    btc = None
    syms = []
    for p in files:
        with gzip.open(p, "rt") as fh: D = json.load(fh)
        for key in ("oi", "crowd", "whale", "taker"): D[key] = {int(k): v for k, v in D[key].items()}
        D["fund"] = [tuple(x) for x in D["fund"]]
        if D["sym"] == "BTCUSDT": btc = {x[0]: x[4] for x in D["k"]}
        if not D["crowd"] or not D["whale"] or not D["oi"]: continue
        k = D["k"]; c = [x[4] for x in k]; rsi = M.rsi_series(c)
        t_first = min(D["crowd"])
        si = len(syms); syms.append(D["sym"])
        for i in range(168, len(k) - HZ - 1, STEP):
            if k[i][0] < t_first + 24 * 3600: continue
            f = M.features(D, i, rsi=rsi)
            if not f or f["crowd"] is None or f["whale"] is None or f["oi24"] is None: continue
            up = max(x[2] for x in k[i + 1:i + 1 + HZ]) / c[i] - 1
            dn = min(x[3] for x in k[i + 1:i + 1 + HZ]) / c[i] - 1
            S.append((si, f["t"], f, up, dn))
    return S, syms, btc


def wilson(h, n, z=1.96):
    if not n: return 0
    p = h / n; d = 1 + z * z / n
    return (p + z * z / (2 * n) - z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n))) / d


def episodes(idx, S):
    last, e = {}, 0
    for j in sorted(idx, key=lambda j: (S[j][0], S[j][1])):
        s, t = S[j][0], S[j][1]
        if s not in last or t - last[s] >= 24 * 3600: e += 1
        last[s] = t
    return e


def bits(mask):
    b = bin(mask)[2:][::-1]
    return [j for j, ch in enumerate(b) if ch == "1"]


def mk(flags):
    """список bool → битовая маска (бит j = точка j)"""
    ba = bytearray((len(flags) + 7) // 8)
    for j, v in enumerate(flags):
        if v: ba[j >> 3] |= 1 << (j & 7)
    return int.from_bytes(bytes(ba), "little")


def pc(m):
    return m.bit_count() if hasattr(m, "bit_count") else bin(m).count("1")


def main():
    lock = OUT / "sqz_bt.running"
    lock.write_text(str(os.getpid()))  # сканер терминала ждёт, пока бэктест качает данные
    try:
        if "--norefetch" not in sys.argv: fetch()
    finally:
        lock.unlink(missing_ok=True)
    print("считаю признаки…", flush=True)
    S, syms, btc = samples()
    N = len(S)
    if N < 1000: sys.exit(f"мало данных: {N} точек")
    ts = sorted(x[1] for x in S); mid = ts[N // 2]
    span = (ts[-1] - ts[0]) / 86400
    ALL = (1 << N) - 1
    H1 = mk([x[1] < mid for x in S]); H2 = ALL ^ H1
    def safe(fn, f):
        try: return bool(fn(f))
        except Exception: return False
    C = {c[2]: mk([safe(c[4], x[2]) for x in S]) for c in M.CONDS}
    lab = {c[2]: c[3] for c in M.CONDS}
    L = []; P = L.append
    P(f"БЭКТЕСТ ВЗВОДА · Binance · {len(syms)} монет · {span:.0f} дней ({time.strftime('%d.%m', time.gmtime(ts[0]))}–{time.strftime('%d.%m', time.gmtime(ts[-1]))}) · {N} точек (каждые {STEP} ч)")
    model = dict(made=int(time.time()), days=round(span), coins=len(syms))
    for side, name, tgt, col in (("L", "ЛОНГ-ВЗВОД (ждём сквиз вверх)", TGT, 3), ("S", "ШОРТ-ВЗВОД (ждём откат вниз)", -TGT_S, 4)):
        hitf = (lambda x: x[3] >= tgt) if side == "L" else (lambda x: x[4] <= tgt)
        T = mk([hitf(x) for x in S])
        base, b1, b2 = pc(T) / N, pc(T & H1) / max(pc(H1), 1), pc(T & H2) / max(pc(H2), 1)
        conds = [c for c in M.CONDS if c[0] == side]
        keys = [c[2] for c in conds]; fam_of = {c[2]: c[1] for c in conds}
        res = []
        for r in range(1, 5):
            for combo in itertools.combinations(keys, r):
                if len({fam_of[k] for k in combo}) < r: continue
                m = ALL
                for k in combo:
                    m &= C[k]
                    if not m: break
                n = pc(m)
                if n < 40: continue
                h = pc(m & T); n1, n2 = pc(m & H1), pc(m & H2); h1, h2 = pc(m & T & H1), pc(m & T & H2)
                res.append(dict(c=combo, n=n, h=h, p=h / n, lb=wilson(h, n), n1=n1, n2=n2,
                                p1=h1 / n1 if n1 else 0, p2=h2 / n2 if n2 else 0, m=m))
        ok = [x for x in res if x["n1"] >= 15 and x["n2"] >= 15 and x["p1"] >= 1.5 * b1 and x["p2"] >= 1.5 * b2]
        ok.sort(key=lambda x: -x["lb"])
        for x in ok[:60]: x["ep"] = episodes(bits(x["m"]), S)
        good = [x for x in ok[:60] if x["ep"] >= 15]
        if not base:
            P(""); P(f"{name}: цель не встретилась ни разу — нечего проверять"); continue
        word = f"хай следующих {HZ} ч ≥ +{tgt*100:.0f}%" if side == "L" else f"лой следующих {HZ} ч ≤ {tgt*100:.0f}%"
        P(""); P("═" * 20 + f" {name} " + "═" * 20)
        P(f"Цель: {word}. Обычный шанс: {base*100:.2f}% (1-я половина {b1*100:.2f}%, 2-я {b2*100:.2f}%)")
        P(""); P("Одиночные условия (во сколько раз чаще цель, чем обычно):")
        for x in sorted([x for x in res if len(x["c"]) == 1], key=lambda x: -x["p"]):
            P(f"  ×{x['p']/base:4.1f}  шанс {x['p']*100:5.1f}%  точек {x['n']:5d}  · {lab[x['c'][0]]}")
        P(""); P("Лучшие связки (устойчивы в обеих половинах; сортировка по надёжности):")
        for i, x in enumerate(good[:10], 1):
            P(f"{i:2d}. ×{x['p']/base:4.1f} · шанс {x['p']*100:5.1f}% ({x['h']} из {x['n']}, эпизодов {x['ep']}) · половины {x['p1']*100:.1f}% / {x['p2']*100:.1f}%")
            P("     " + " + ".join(lab[k] for k in x["c"]))
        if not good:
            P("  устойчивых связок нет — на этом периоде индикаторы не дают надёжного преимущества"); continue
        best = good[0]; idx = bits(best["m"])
        ups = [S[j][3] for j in idx]; dns = [S[j][4] for j in idx]
        reg = {}
        for j in idx:
            t = S[j][1]; b0, b7 = (btc or {}).get(t), (btc or {}).get(t - 7 * 86400)
            g = "🔥" if b0 and b7 and b0 / b7 - 1 > 0.03 else "🧊" if b0 and b7 and b0 / b7 - 1 < -0.03 else "середина"
            reg.setdefault(g, []).append(hitf(S[j]))
        last = sorted(idx, key=lambda j: -S[j][1])[:8]
        mv = (lambda j: S[j][3]) if side == "L" else (lambda j: S[j][4])
        P(""); P(f"★ ЛУЧШИЙ НАБОР — {name.split(' (')[0]} (идёт в сканер терминала):")
        P("   " + " + ".join(lab[k] for k in best["c"]))
        P(f"   шанс цели: {best['p']*100:.1f}% против обычных {base*100:.2f}% → ×{best['p']/base:.1f} · точек {best['n']}, эпизодов {best['ep']}")
        P(f"   ср. макс. рост за 24ч {sum(ups)/len(ups)*100:+.1f}% · ср. макс. провал {sum(dns)/len(dns)*100:+.1f}%")
        if side == "L": P(f"   +10% за 24ч: {sum(u >= 0.10 for u in ups)/len(ups)*100:.0f}% · провал −15%: {sum(d <= -0.15 for d in dns)/len(dns)*100:.0f}%")
        else: P(f"   −10% за 24ч: {sum(d <= -0.10 for d in dns)/len(dns)*100:.0f}% · рост +15% (выбило бы стоп): {sum(u >= 0.15 for u in ups)/len(ups)*100:.0f}%")
        P("   по режиму BTC: " + " · ".join(f"{g} {sum(v)}/{len(v)}" for g, v in reg.items()))
        P("   последние срабатывания: " + ", ".join(f"{syms[S[j][0]][:-4]} {time.strftime('%d.%m %H:%M', time.gmtime(S[j][1]+3600))} ({mv(j)*100:+.0f}%)" for j in last))
        mult = 3
        vol = sorted([x for x in good if x["p"] >= mult * base], key=lambda x: -x["n"])
        if vol and vol[0] is not best:
            v = vol[0]
            P(f"★ ПО ОБЪЁМУ (больше всего сигналов при шансе ≥ ×{mult}): ×{v['p']/base:.1f}, шанс {v['p']*100:.1f}%, точек {v['n']}, эпизодов {v['ep']}")
            P("   " + " + ".join(lab[k] for k in v["c"]))
        model["long" if side == "L" else "short"] = dict(
            conds=list(best["c"]), labels=[lab[k] for k in best["c"]], p=best["p"], base=base, lift=best["p"] / base,
            n=best["n"], ep=best["ep"], p1=best["p1"], p2=best["p2"], target=tgt, hz=HZ,
            alt=[dict(conds=list(x["c"]), labels=[lab[k] for k in x["c"]], p=x["p"], lift=x["p"] / base, n=x["n"], ep=x["ep"]) for x in good[1:6]])
    (OUT / "sqz_model.json").write_text(json.dumps(model, ensure_ascii=False, indent=1))
    P(""); P("Осторожно: 29 дней — короткий период, перебор тысяч связок даёт и случайные совпадения. Наборы отобраны по обеим половинам,")
    P("но это не гарантия: в жизни шанс будет ниже бэктеста. Используй как фильтр «где искать», а не как сигнал на вход.")
    rep = "\n".join(L); (OUT / "sqz_report.txt").write_text(rep); print("\n" + rep, flush=True)


if __name__ == "__main__":
    main()
