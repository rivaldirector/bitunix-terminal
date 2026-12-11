#!/usr/bin/env bash
# Установка бота карточек пампов (pumpcard.py) на этот сервер.
# Повторный запуск безопасен: обновляет настройки и перезапускает службу.
#
#   sudo bash /opt/bitunix-terminal/deploy/pumpcard-install.sh <ТОКЕН_БОТА> <ID_ЧАТА>
#
# ID чата: напиши боту любое сообщение и запусти
#   bash /opt/bitunix-terminal/deploy/pumpcard-install.sh <ТОКЕН_БОТА> chatid
set -euo pipefail
APP_DIR=/opt/bitunix-terminal
ENV_FILE=/etc/pumpcard.env
TOKEN="${1:-}"; CHAT="${2:-}"

[ "$(id -u)" = 0 ] || { echo "Запусти от root"; exit 1; }
[ -n "$TOKEN" ] || { echo "Укажи токен бота: pumpcard-install.sh <ТОКЕН> <ID_ЧАТА>"; exit 1; }

if [ "$CHAT" = chatid ] || [ -z "$CHAT" ]; then
  echo "==> Последние чаты, писавшие боту (напиши ему что-нибудь, если пусто):"
  curl -fsS "https://api.telegram.org/bot$TOKEN/getUpdates" | python3 -c '
import json,sys
seen=set()
for u in json.load(sys.stdin).get("result",[]):
    m=u.get("message") or u.get("channel_post") or u.get("my_chat_member") or {}
    c=m.get("chat") or {}
    if c.get("id") and c["id"] not in seen:
        seen.add(c["id"]); print("  ID:", c["id"], "|", c.get("title") or c.get("username") or c.get("first_name"))
print("  (пусто — напиши боту /start и повтори)" if not seen else "Повтори установку с нужным ID вторым аргументом.")'
  exit 0
fi

echo "==> Пакеты"
apt-get install -y -q python3-requests python3-pil fonts-dejavu-core >/dev/null

echo "==> Настройки ($ENV_FILE)"
touch "$ENV_FILE"; chmod 600 "$ENV_FILE"
setv() { grep -v "^$1=" "$ENV_FILE" > "$ENV_FILE.tmp" || true; echo "$1=$2" >> "$ENV_FILE.tmp"; mv "$ENV_FILE.tmp" "$ENV_FILE"; chmod 600 "$ENV_FILE"; }
setv PUMP_BOT_TOKEN "$TOKEN"
setv PUMP_CHAT_ID "$CHAT"
setv PUMP_HOME /var/lib/pumpcard
grep -q '^PUMP_BRAND=' "$ENV_FILE" || echo "PUMP_BRAND=PUMP RADAR" >> "$ENV_FILE"

echo "==> Служба pumpcard"
cat > /etc/systemd/system/pumpcard.service <<EOF
[Unit]
Description=pumpcard — карточки пампов Bybit в Telegram
After=network-online.target
Wants=network-online.target

[Service]
Environment=PUMP_ENV_FILE=$ENV_FILE
ExecStart=/usr/bin/python3 -u $APP_DIR/pumpcard.py
Restart=on-failure
RestartSec=30
Nice=10
MemoryMax=150M

[Install]
WantedBy=multi-user.target
EOF

# автообновление терминала (git pull раз в 5 минут) пусть перезапускает и pumpcard
UPD=/etc/systemd/system/bitunix-terminal-update.service
if [ -f "$UPD" ] && ! grep -q pumpcard "$UPD"; then
  sed -i 's/systemctl restart bitunix-terminal ||/{ systemctl restart bitunix-terminal; systemctl try-restart pumpcard; } ||/' "$UPD"
fi

systemctl daemon-reload
echo "==> Проверка: рисую и отправляю карточку SOLUSDT"
PUMP_ENV_FILE=$ENV_FILE python3 "$APP_DIR/pumpcard.py" --test SOLUSDT | tail -1 || true
systemctl enable --now pumpcard
systemctl restart pumpcard
sleep 3
journalctl -u pumpcard -n 3 --no-pager
echo
echo "Готово. Лог: journalctl -u pumpcard -f   Пауза: touch /var/lib/pumpcard/off   Снять паузу: rm /var/lib/pumpcard/off"
