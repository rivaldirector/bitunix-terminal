#!/usr/bin/env python3
"""Выгрузка закрытых позиций Bitunix (по умолчанию только SHORT) с момента подключения API.

    python3 tools/export_shorts.py                 # шорты с 2026-12-11
    python3 tools/export_shorts.py --since 2026-12-01 --all   # все стороны с даты

Печатает таблицу и итоги, сохраняет CSV в /root/bitunix_shorts.csv.
Ключи берёт из /etc/bitunix-terminal.env (или .env рядом с терминалом).
"""
import csv
import datetime as dt
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
import bitunix_terminal as bt  # noqa: E402

ENV = "/etc/bitunix-terminal.env"
if os.path.exists(ENV):
    for line in open(ENV, encoding="utf-8"):
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip())
bt.load_env()

since = "2026-12-11"
if "--since" in sys.argv:
    since = sys.argv[sys.argv.index("--since") + 1]
only_short = "--all" not in sys.argv
start_ms = int(dt.datetime.strptime(since, "%Y-%m-%d").replace(tzinfo=dt.timezone.utc).timestamp() * 1000)

LONG = {"LONG", "BUY", "1"}
items, skip = [], 0
while True:
    data = bt.request("/api/v1/futures/position/get_history_positions",
                      {"startTime": start_ms, "skip": skip, "limit": 100}) or {}
    page = data.get("positionList", []) if isinstance(data, dict) else data
    items.extend(page)
    total = data.get("total") if isinstance(data, dict) else None
    skip += len(page)
    if not page or len(page) < 100 or (total is not None and skip >= int(total)):
        break

f = bt.f
rows = []
for p in items:
    raw = str(p.get("side", "")).upper()
    entry, close, qty, lev = f(p.get("entryPrice")), f(p.get("closePrice")), f(p.get("maxQty")), f(p.get("leverage"))
    # сторона: по API, но сверяем с фактом (цена упала и PnL до комиссий > 0 => шорт)
    side = "LONG" if raw in LONG else "SHORT"
    pnl, fee, funding = f(p.get("realizedPNL")), f(p.get("fee")), f(p.get("funding"))
    gross = pnl - fee - funding  # realizedPNL уже включает комиссии и фандинг (они отрицательные)
    if entry and close and abs(close - entry) / entry > 0.0005 and abs(gross) > 1e-6:
        side = "SHORT" if (close - entry) * gross < 0 else "LONG"
    if only_short and side != "SHORT":
        continue
    margin = entry * qty / lev if lev else 0
    move = (entry - close) / entry * 100 if (entry and close) else 0  # для шорта: + значит цена упала
    if side == "LONG":
        move = -move
    to_s = lambda ms: dt.datetime.fromtimestamp(int(ms) / 1000, dt.timezone.utc).strftime("%m-%d %H:%M") if ms else ""
    hold_h = (int(p.get("mtime") or 0) - int(p.get("ctime") or 0)) / 3_600_000
    rows.append({
        "open_utc": to_s(p.get("ctime")), "close_utc": to_s(p.get("mtime")), "symbol": p.get("symbol"),
        "side": side, "lev": int(lev), "mode": "cross" if str(p.get("marginMode")).upper() == "CROSS" else "iso",
        "qty": qty, "entry": entry, "close": close, "move_pct": round(move, 2),
        "pnl": round(pnl, 2), "fee": round(fee, 2), "funding": round(funding, 2),
        "margin": round(margin, 2), "roe_pct": round(pnl / margin * 100, 1) if margin else 0,
        "hold_h": round(hold_h, 1), "liq_qty": f(p.get("liqQty")),
    })
rows.sort(key=lambda r: r["open_utc"])

out = "/root/bitunix_shorts.csv" if os.access("/root", os.W_OK) else "bitunix_shorts.csv"
with open(out, "w", newline="", encoding="utf-8") as fh:
    w = csv.DictWriter(fh, fieldnames=list(rows[0].keys()) if rows else ["empty"])
    w.writeheader(); w.writerows(rows)

hdr = f"{'#':>2} {'открыта UTC':11} {'монета':12} {'плечо':>5} {'вход':>11} {'выход':>11} {'ход%':>7} {'PnL':>9} {'ROE%':>7} {'часы':>6}"
print(hdr); print("-" * len(hdr))
for i, r in enumerate(rows, 1):
    liq = " ЛИКВ" if r["liq_qty"] else ""
    print(f"{i:>2} {r['open_utc']:11} {r['symbol']:12} {r['lev']:>4}x {r['entry']:>11.6g} {r['close']:>11.6g} "
          f"{r['move_pct']:>7.2f} {r['pnl']:>9.2f} {r['roe_pct']:>7.1f} {r['hold_h']:>6.1f}{liq}")
wins = [r for r in rows if r["pnl"] > 0]
tot = sum(r["pnl"] for r in rows)
print("-" * len(hdr))
print(f"Сделок: {len(rows)} | в плюс: {len(wins)} | винрейт: {len(wins)/len(rows)*100:.0f}% | "
      f"итого PnL: {tot:.2f} USDT | комиссии: {sum(r['fee'] for r in rows):.2f} | фандинг: {sum(r['funding'] for r in rows):.2f}"
      if rows else f"Закрытых {'шортов' if only_short else 'позиций'} с {since} не найдено (всего записей от биржи: {len(items)})")
print(f"CSV: {out}")
