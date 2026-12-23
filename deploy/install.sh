#!/usr/bin/env bash
# Установка Bitunix Terminal на сервер с уже работающим nginx.
# Терминал встаёт по адресу https://<DOMAIN>/terminal/ внутри существующего сайта.
# Повторный запуск безопасен: обновляет код и перезапускает сервис.
#
#   sudo bash /opt/bitunix-terminal/deploy/install.sh lookup.markets
set -euo pipefail

DOMAIN="${1:-}"
APP_DIR=/opt/bitunix-terminal
ENV_FILE=/etc/bitunix-terminal.env
SNIPPET=/etc/nginx/snippets/bitunix-terminal.conf
PORT=8765

[ "$(id -u)" = 0 ] || { echo "Запусти через sudo/root"; exit 1; }
[ -n "$DOMAIN" ] || { echo "Укажи домен: install.sh lookup.markets"; exit 1; }

echo "==> Настройки ($ENV_FILE)"
if [ ! -f "$ENV_FILE" ]; then
  PASS=$(python3 -c 'import secrets;print(secrets.token_urlsafe(18))')
  cat > "$ENV_FILE" <<EOF
BITUNIX_TERMINAL_HOST=127.0.0.1
BITUNIX_TERMINAL_PORT=$PORT
TERMINAL_PASSWORD=$PASS
# Ключи Bitunix (только чтение). Можно оставить пустыми и ввести в вебе.
BITUNIX_API_KEY=
BITUNIX_SECRET_KEY=
EOF
  NEW_PASS=1
fi
chmod 600 "$ENV_FILE"
grep -qE '^TERMINAL_PASSWORD=.+|^TERMINAL_PUBLIC=(1|true|yes)' "$ENV_FILE" || { echo "В $ENV_FILE задай TERMINAL_PASSWORD или TERMINAL_PUBLIC=1"; exit 1; }

echo "==> Сервис systemd"
cat > /etc/systemd/system/bitunix-terminal.service <<EOF
[Unit]
Description=Bitunix Terminal
After=network-online.target
Wants=network-online.target

[Service]
EnvironmentFile=$ENV_FILE
ExecStart=/usr/bin/python3 $APP_DIR/bitunix_terminal.py --no-browser
Restart=always
RestartSec=3
DynamicUser=yes
StateDirectory=bitunix-terminal
NoNewPrivileges=yes
ProtectSystem=strict
ProtectHome=yes
PrivateTmp=yes

[Install]
WantedBy=multi-user.target
EOF

# Автообновление из GitHub каждые 5 минут (без секретов в GitHub)
cat > /etc/systemd/system/bitunix-terminal-update.service <<EOF
[Unit]
Description=Bitunix Terminal: git pull + restart

[Service]
Type=oneshot
Environment=GIT_SSH_COMMAND=ssh -i /root/.ssh/bitunix_deploy -o IdentitiesOnly=yes
ExecStart=/bin/sh -c 'cd $APP_DIR && old=\$(git rev-parse HEAD) && git pull -q --ff-only && [ "\$old" != "\$(git rev-parse HEAD)" ] && { systemctl restart bitunix-terminal; systemctl try-restart pumpcard; } || true'
EOF
cat > /etc/systemd/system/bitunix-terminal-update.timer <<EOF
[Unit]
Description=Bitunix Terminal auto-update

[Timer]
OnBootSec=2min
OnUnitActiveSec=5min

[Install]
WantedBy=timers.target
EOF

systemctl daemon-reload
systemctl enable --now bitunix-terminal.service bitunix-terminal-update.timer
systemctl restart bitunix-terminal.service
sleep 2
curl -fs "http://127.0.0.1:$PORT/healthz" >/dev/null || { echo "Терминал не поднялся:"; journalctl -u bitunix-terminal -n 30 --no-pager; exit 1; }

echo "==> nginx"
mkdir -p /etc/nginx/snippets
cat > "$SNIPPET" <<EOF
# Bitunix Terminal
location = /terminal { return 301 /terminal/; }
location /terminal/ {
    proxy_pass http://127.0.0.1:$PORT/;
    proxy_set_header Host \$host;
    proxy_set_header X-Forwarded-For \$proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto \$scheme;
    proxy_read_timeout 30s;
}
EOF

# Вставляем include в HTTPS-блок сайта DOMAIN (с бэкапом и откатом при ошибке)
python3 - "$DOMAIN" "$SNIPPET" <<'PY'
import glob, os, re, shutil, sys, time
domain, snippet = sys.argv[1], sys.argv[2]
inc = f"include {snippet};"
files = sorted(set(glob.glob("/etc/nginx/sites-enabled/*") + glob.glob("/etc/nginx/conf.d/*.conf")))
for path in files:
    real = os.path.realpath(path)
    txt = open(real, encoding="utf-8").read()
    if inc in txt:
        print(f"   include уже есть в {real}"); sys.exit(0)
for path in files:
    real = os.path.realpath(path)
    txt = open(real, encoding="utf-8").read()
    # разбиваем на server { ... } блоки с учётом вложенных скобок
    i = 0
    while True:
        m = re.search(r'\bserver\s*\{', txt[i:])
        if not m: break
        start = i + m.start(); j = i + m.end(); depth = 1
        while depth and j < len(txt):
            depth += {'{': 1, '}': -1}.get(txt[j], 0); j += 1
        block = txt[start:j]
        sn = re.search(r'^[ \t]*server_name[^;]*\b' + re.escape(domain) + r'\b[^;]*;[^\n]*\n', block, re.M)
        if sn and re.search(r'listen[^;]*443', block):
            pos = start + sn.end()
            os.makedirs("/root/nginx-backups", exist_ok=True)
            bak = f"/root/nginx-backups/{os.path.basename(real)}.{int(time.time())}"
            shutil.copy2(real, bak)
            open(real, "w", encoding="utf-8").write(txt[:pos] + f"    {inc}\n" + txt[pos:])
            print(f"   добавлено в {real} (бэкап: {bak})")
            open("/tmp/bitunix_nginx_bak", "w").write(f"{real}\n{bak}\n")
            sys.exit(0)
        i = j
print(f"   НЕ нашёл HTTPS-блок с server_name {domain}. Добавь вручную в нужный server {{}}:\n   {inc}")
sys.exit(2)
PY

if nginx -t 2>/tmp/nginx_test.log; then
  systemctl reload nginx
else
  echo "nginx -t не прошёл, откатываю:"; cat /tmp/nginx_test.log
  if [ -f /tmp/bitunix_nginx_bak ]; then
    { read -r real; read -r bak; } < /tmp/bitunix_nginx_bak; cp "$bak" "$real"; nginx -t && systemctl reload nginx
  fi
  exit 1
fi
rm -f /tmp/bitunix_nginx_bak

echo
echo "================================================"
echo " Готово: https://$DOMAIN/terminal/"
if [ "${NEW_PASS:-}" = 1 ]; then
  echo " Пароль для входа: $(grep '^TERMINAL_PASSWORD=' "$ENV_FILE" | cut -d= -f2-)"
  echo " (сохрани его; хранится в $ENV_FILE)"
fi
echo "================================================"
