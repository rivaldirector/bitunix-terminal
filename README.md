# Bitunix Terminal

Дашборд открытых фьючерсных позиций Bitunix: вход, марк-цена, PnL, ROE, стоп-лосс, тейк-профит, риск/цель, R:R, ликвидация, маржа, комиссии и фандинг. Обновление каждые 2–10 секунд.

Один файл на Python без зависимостей. На сервере работает за nginx (или Caddy) с HTTPS и входом по паролю.

## Установка на сервер с nginx (основной вариант)

Терминал встаёт внутрь уже работающего сайта: `https://<домен>/terminal/`. Нужен только Python 3 (в Ubuntu есть) и deploy key `~/.ssh/bitunix_deploy` для доступа к репозиторию.

```bash
GIT_SSH_COMMAND="ssh -i ~/.ssh/bitunix_deploy -o IdentitiesOnly=yes" \
  git clone git@github.com:rivaldirector/bitunix-terminal.git /opt/bitunix-terminal
bash /opt/bitunix-terminal/deploy/install.sh lookup.markets
```

Установщик:
- создаёт `/etc/bitunix-terminal.env` со случайным паролем (покажет его в конце);
- запускает сервис `bitunix-terminal` (systemd, только на 127.0.0.1);
- добавляет `include` с `location /terminal/` в HTTPS-блок сайта, проверяет `nginx -t`, откатывается при ошибке (бэкап в `/root/nginx-backups`);
- включает автообновление: каждые 5 минут `git pull`, при изменениях перезапуск.

Ключи Bitunix: ввести в вебе или прописать в `/etc/bitunix-terminal.env`, затем `systemctl restart bitunix-terminal`.

Публичный режим (без пароля, только просмотр): `TERMINAL_PUBLIC=1` в `/etc/bitunix-terminal.env`. Ключи тогда задаются только на сервере, менять их через веб нельзя.

Логи: `journalctl -u bitunix-terminal -f`

## Отдельный сервер без nginx (Docker + Caddy)

```bash
curl -fsSL https://get.docker.com | sh
cp .env.example .env && nano .env   # DOMAIN, TERMINAL_PASSWORD, ключи
docker compose up -d --build
```

## Локально, без сервера

```bash
python3 bitunix_terminal.py          # http://127.0.0.1:8765
python3 bitunix_terminal.py --demo   # тестовые данные без ключей
```

## Безопасность

- API-ключ Bitunix создавай **только с правом чтения**, без торговли и вывода. Можно ещё привязать его к IP сервера.
- `.env` не попадает в git (`.gitignore`).
- Если терминал слушает не localhost, без `TERMINAL_PASSWORD` он не запустится.
- Наружу открыт только Caddy (HTTPS), сам терминал снаружи недоступен.
