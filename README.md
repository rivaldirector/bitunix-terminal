# Bitunix Terminal

Дашборд открытых фьючерсных позиций Bitunix: вход, марк-цена, PnL, ROE, стоп-лосс, тейк-профит, риск/цель, R:R, ликвидация, маржа, комиссии и фандинг. Обновление каждые 2–10 секунд.

Один файл на Python без зависимостей. На сервере работает за Caddy с HTTPS и входом по паролю.

## Деплой на сервер (Ubuntu/Debian, один раз)

Нужно: сервер с Docker, домен (A-запись указывает на IP сервера), открытые порты 80 и 443.

```bash
# 1. Docker, если ещё нет
curl -fsSL https://get.docker.com | sh

# 2. Код
sudo git clone https://github.com/<you>/bitunix-terminal.git /opt/bitunix-terminal
cd /opt/bitunix-terminal

# 3. Настройки
cp .env.example .env
nano .env        # DOMAIN, TERMINAL_PASSWORD, ключи Bitunix (только чтение)

# 4. Запуск
docker compose up -d --build
```

Через минуту терминал откроется по адресу `https://<твой домен>`. Вход по паролю из `TERMINAL_PASSWORD`.

Сгенерировать пароль: `openssl rand -base64 24`

## Обновление

Вручную: `cd /opt/bitunix-terminal && git pull && docker compose up -d --build`

Автоматически: добавь в репозиторий секреты `SERVER_HOST`, `SERVER_USER`, `SERVER_SSH_KEY`, `SERVER_PATH`, и после этого каждый push в `main` будет обновлять сервер (`.github/workflows/deploy.yml`).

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

## Логи

`docker compose logs -f terminal`
