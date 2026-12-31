"""Бухгалтерия терминала: настройки, выводы, пополнения, журнал эквити. Хранится в JSON на сервере.

Папка: $STATE_DIRECTORY (systemd StateDirectory=bitunix-terminal) или $BT_STATE_DIR, локально — ~/.bitunix-terminal.
Запись — только с PIN (терминал может быть публичным).
"""
import hashlib
import hmac
import json
import os
import secrets
import threading
import time

LOCK = threading.Lock()
DEFAULT = {
    "split_21500_v1": True,
    "settings": {
        "start_date": "2026-12-19",
        "start_balance": 21500.0,
        "reinvest_pct": 0.0,
        "participants": [
            {"id": "investor", "name": "Инвестор", "share": 80.0},
            {"id": "trader", "name": "Трейдер", "share": 20.0},
        ],
    },
    "pin": None,  # {"salt":..., "hash":...}
    "withdrawals": [],  # {"id","date","participant","amount","note","ts"}
    "deposits": [],     # {"id","date","amount","note","ts"}
}


def state_dir():
    for d in (os.environ.get("STATE_DIRECTORY", "").split(":")[0], os.environ.get("BT_STATE_DIR")):
        if d:
            return d
    if os.environ.get("INVOCATION_ID"):  # под systemd без StateDirectory — домашней папки нет
        return None
    return os.path.join(os.path.expanduser("~"), ".bitunix-terminal")


def _path(name):
    d = state_dir()
    return os.path.join(d, name) if d else None


def writable():
    d = state_dir()
    if not d:
        return False
    try:
        os.makedirs(d, exist_ok=True)
        t = os.path.join(d, ".w")
        with open(t, "w") as fh:
            fh.write("1")
        os.remove(t)
        return True
    except OSError:
        return False


def load():
    p = _path("ledger.json")
    data = json.loads(json.dumps(DEFAULT))
    if p and os.path.exists(p):
        try:
            with open(p, encoding="utf-8") as fh:
                got = json.load(fh)
            data.update({k: v for k, v in got.items() if k in data})
            data["settings"] = {**DEFAULT["settings"], **(got.get("settings") or {})}
            # Apply the agreed split to the old configuration until the next PIN-protected save.
            st = data["settings"]
            if not got.get("split_21500_v1") and st["start_balance"] == 22000 and st["start_date"] == "2026-12-19" and {x["id"]: x["share"] for x in st["participants"]} == {"investor":50,"trader":50}:
                st["start_balance"] = 21500.0
                for x in st["participants"]:
                    x["share"] = 20 if x["id"] == "trader" else 80
        except (OSError, ValueError) as err:
            raise RuntimeError("Не удалось прочитать бухгалтерию") from err
    return data


def save(data):
    p = _path("ledger.json")
    if not p:
        raise RuntimeError("нет папки для хранения")
    os.makedirs(os.path.dirname(p), exist_ok=True)
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=1)
    os.replace(tmp, p)


def _hash(pin, salt):
    return hashlib.pbkdf2_hmac("sha256", str(pin).encode(), salt.encode(), 120_000).hex()


def check_pin(data, pin):
    pi = data.get("pin")
    if not pi:
        return False
    ok = hmac.compare_digest(_hash(pin or "", pi["salt"]), pi["hash"])
    if not ok:
        time.sleep(0.7)  # притормаживаем перебор
    return ok


def public(data):
    """То, что можно отдать странице (без хэша PIN)."""
    return {"settings": data["settings"], "withdrawals": data["withdrawals"], "deposits": data["deposits"],
            "hasPin": bool(data.get("pin")), "storage": writable()}


def _num(v, lo=None, hi=None):
    x = float(v)
    if x != x or (lo is not None and x < lo) or (hi is not None and x > hi):
        raise ValueError("число вне диапазона")
    return x


def _date(v):
    time.strptime(str(v), "%Y-%m-%d")
    return str(v)


def apply(action, body):
    """Изменение бухгалтерии. Возвращает (ok, payload|error)."""
    with LOCK:
        if not writable():
            return False, "На сервере не настроена папка для хранения (см. инструкцию на странице)."
        data = load()
        if action == "pin":
            new = str(body.get("new_pin", ""))
            if not (4 <= len(new) <= 32):
                return False, "PIN — от 4 до 32 символов"
            if data.get("pin") and not check_pin(data, body.get("pin")):
                return False, "Неверный текущий PIN"
            salt = secrets.token_hex(16)
            data["pin"] = {"salt": salt, "hash": _hash(new, salt)}
            save(data)
            return True, public(data)
        if not check_pin(data, body.get("pin")):
            return False, "Неверный PIN" if data.get("pin") else "Сначала задай PIN"
        try:
            if action == "settings":
                s = body.get("settings") or {}
                st = data["settings"]
                if "start_date" in s:
                    st["start_date"] = _date(s["start_date"])
                if "start_balance" in s:
                    st["start_balance"] = _num(s["start_balance"], 0, 1e9)
                if "reinvest_pct" in s:
                    st["reinvest_pct"] = _num(s["reinvest_pct"], 0, 100)
                if "participants" in s:
                    ps = []
                    for p in s["participants"][:10]:
                        name = str(p.get("name", "")).strip()[:40]
                        pid = str(p.get("id") or "").strip()[:40] or secrets.token_hex(4)
                        if name:
                            ps.append({"id": pid, "name": name, "share": _num(p.get("share", 0), 0, 100)})
                    if not ps or abs(sum(p["share"] for p in ps) - 100) > 0.01:
                        return False, "Доли участников должны в сумме давать 100%"
                    st["participants"] = ps
            elif action == "withdraw":
                pid = str(body.get("participant", ""))
                if pid not in {p["id"] for p in data["settings"]["participants"]}:
                    return False, "Неизвестный участник"
                rid = str(body.get("request_id") or secrets.token_hex(12))
                if len(rid)>64 or not rid.isalnum():
                    return False, "Некорректный номер операции"
                if any(w["id"]==rid for w in data["withdrawals"]):
                    return True, public(data)
                if "previous" in body and abs(float(body["previous"])-sum(w["amount"] for w in data["withdrawals"] if w["participant"]==pid and w["date"]>=data["settings"]["start_date"]))>0.001:
                    return False, "Выплаты изменились. Обновите страницу."
                data["withdrawals"].append({"id": rid, "date": _date(body.get("date")), "participant": pid,
                                            "amount": _num(body.get("amount"), 0.01, 1e9),
                                            "note": str(body.get("note", ""))[:200], "ts": int(time.time() * 1000)})
            elif action == "deposit":
                data["deposits"].append({"id": secrets.token_hex(6), "date": _date(body.get("date")),
                                         "amount": _num(body.get("amount"), 0.01, 1e9),
                                         "note": str(body.get("note", ""))[:200], "ts": int(time.time() * 1000)})
            elif action == "delete":
                kind, rid = body.get("kind"), str(body.get("id", ""))
                if kind not in ("withdrawals", "deposits"):
                    return False, "kind"
                before = len(data[kind])
                data[kind] = [x for x in data[kind] if x["id"] != rid]
                if len(data[kind]) == before:
                    return False, "Запись не найдена"
            else:
                return False, "unknown action"
        except (ValueError, TypeError) as e:
            return False, "Неверные данные: " + str(e)
        save(data)
        return True, public(data)


# ---------- журнал эквити (для просадки и динамики)
def log_equity(row):
    p = _path("equity.jsonl")
    if not p or not writable():
        return
    with LOCK:
        with open(p, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(row) + "\n")
        # раз в сутки подрезаем до 120 дней
        try:
            if os.path.getsize(p) > 2_000_000:
                cut = time.time() * 1000 - 120 * 86400_000
                rows = [l for l in open(p, encoding="utf-8") if json.loads(l).get("t", 0) >= cut]
                with open(p, "w", encoding="utf-8") as fh:
                    fh.writelines(rows)
        except (OSError, ValueError):
            pass


def equity_log(since_ms=0):
    p = _path("equity.jsonl")
    out = []
    if p and os.path.exists(p):
        try:
            for line in open(p, encoding="utf-8"):
                r = json.loads(line)
                if r.get("t", 0) >= since_ms:
                    out.append(r)
        except (OSError, ValueError):
            pass
    return out
