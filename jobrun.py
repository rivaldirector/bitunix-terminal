"""Запуск бэктеста из jobs.json и отправка отчёта в Telegram (бот и чат из /etc/pumpcard.env).
Вызывается терминалом через systemd-run:  python3 jobrun.py <id> <скрипт> <файл-отчёта> [аргументы…]"""
import os, subprocess, sys, time
HERE = os.path.dirname(os.path.abspath(__file__))
D = os.environ.get("PUMP_HOME", "/var/lib/pumpcard")
jid, script, report, args = sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4:]
os.makedirs(D, exist_ok=True)
log = os.path.join(D, f"job_{jid}.txt")
t0 = time.time()
with open(log, "w") as fh:
    rc = subprocess.call([sys.executable, "-u", os.path.join(HERE, script), *args], stdout=fh, stderr=subprocess.STDOUT, cwd=HERE)
env = {}
for path in ("/etc/pumpcard.env", "/opt/gridbot/.env"):
    try:
        for line in open(path):
            if "=" in line and not line.startswith("#"):
                k, v = line.strip().split("=", 1); env.setdefault(k.strip(), v.strip().strip('"').strip("'"))
    except OSError:
        pass
tok, chat = env.get("PUMP_BOT_TOKEN") or env.get("TELEGRAM_BOT_TOKEN"), env.get("PUMP_CHAT_ID")
rp = os.path.join(D, report)
out = rp if os.path.exists(rp) and os.path.getmtime(rp) >= t0 else log
if tok and chat:
    import requests
    mins = (time.time() - t0) / 60
    try:
        with open(out, "rb") as fh:
            requests.post(f"https://api.telegram.org/bot{tok}/sendDocument", timeout=60,
                          data={"chat_id": chat, "caption": f"📊 Отчёт бэктеста {script} ({'готов' if rc == 0 else 'ошибка, код ' + str(rc)}, {mins:.0f} мин)"},
                          files={"document": (os.path.basename(out), fh, "text/plain")})
    except Exception as e:
        print("ТГ:", e)
